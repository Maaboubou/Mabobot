"""Discover chat controls, edit drafts and submit text or quote replies."""

from __future__ import annotations

import difflib
import re
import time
from pathlib import Path
from typing import Any

from mabowx.core import uia
from mabowx.core.clipboard import set_text
from mabowx.core.locks import (
    check_emergency_stop,
    current_ui_deadline,
    deadline_after,
    EmergencyStopError,
    poll_wait,
    uilock,
)
from mabowx.core.selectors import runtime_selector
from mabowx.logger import wxlog
from mabowx.param import WxResponse
from mabowx.utils.wechat_emoji import WECHAT_EMOJI_NAMES, WECHAT_EMOJI_PATTERN

from .controls import _prune_chat_lists, group_chat_id
from .mentions import MENTION_OBJECT_CHARACTER


def text_similarity(left: str, right: str) -> float:
    if not left and not right:
        return 1.0
    return difflib.SequenceMatcher(None, left, right).ratio()


def _edit_text_matches(actual: str, expected: str, *, contains: bool) -> bool:
    actual = actual.replace("\r\n", "\n").replace("\r", "\n")
    expected = expected.replace("\r\n", "\n").replace("\r", "\n")
    matched = expected in actual if contains else actual == expected
    if MENTION_OBJECT_CHARACTER not in actual:
        return matched

    parts = []
    offset = 0
    for emoji in WECHAT_EMOJI_PATTERN.finditer(expected):
        if emoji[1] not in WECHAT_EMOJI_NAMES:
            continue
        parts.append(re.escape(expected[offset:emoji.start()]))
        parts.append(f"(?:{re.escape(emoji[0])}|{MENTION_OBJECT_CHARACTER})")
        offset = emoji.end()
    if not parts:
        return matched
    parts.append(re.escape(expected[offset:]))

    # ValuePattern may expose a rendered emoji as one object character.
    # Check that the surrounding text and the position of each emoji still match.
    pattern = "".join(parts)
    match = re.search(pattern, actual) if contains else re.fullmatch(pattern, actual)
    return match is not None


def _send_unconfirmed() -> WxResponse:
    return WxResponse.failure(
        "发送后未能确认完成", {"error_code": "send_unconfirmed", "send_unconfirmed": True},
    )


class _ComposerMixin:
    def _control_generation(self, deadline=None):
        root = getattr(self.root, "control", None)
        try:
            runtime_id = tuple(root.GetRuntimeId()) or id(root)
        except Exception:
            runtime_id = id(root)
        return getattr(self.root, "HWND", None), self._get_chat_name(deadline), runtime_id

    def _sync_control_generation(self, generation) -> None:
        old = getattr(self, "_control_cache_key", None)
        if old is not None and generation != old:
            self._page = self._input = self._send_btn = self._message_list = None
        self._control_cache_key = generation

    def _get_control(self, slot: str, selector: str, *, deadline=None, timeout=0, search_depth=26):
        deadline = current_ui_deadline() if deadline is None else deadline
        if deadline is not None and time.monotonic() >= deadline:
            return None
        generation = self._control_generation(deadline)
        root = getattr(self.root, "control", None)
        self._sync_control_generation(generation)
        cached = getattr(self, slot, None)
        if uia.control_is_live(cached):
            return cached
        setattr(self, slot, None)
        found = uia.find_descendant(
            root, **runtime_selector(self.root, selector), timeout=timeout,
            deadline=deadline, search_depth=search_depth, max_nodes=600, prune=_prune_chat_lists,
        ) if root is not None else None
        current = self._control_generation(deadline)
        if current != generation:
            self._sync_control_generation(current)
            return None
        if deadline is not None and time.monotonic() >= deadline:
            return None
        setattr(self, slot, found)
        return found

    def init(self) -> None:
        self.refresh(force=True)

    def refresh(self, force: bool = False, *, deadline=None) -> None:
        """Invalidate the generation and discover controls on first use."""
        deadline = current_ui_deadline() if deadline is None else deadline
        self._sync_control_generation(self._control_generation(deadline))
        if force:
            self._page = self._input = self._send_btn = self._message_list = None

    @property
    def page(self):
        return self._get_control("_page", "chat.page")

    @property
    def input_control(self):
        return self._find_edit()

    def _find_edit(self, *, deadline=None):
        return self._get_control("_input", "chat.input", deadline=deadline)

    @property
    def editbox(self):
        return self.input_control

    @property
    def send_button(self):
        return self._get_control("_send_btn", "chat.send_button")

    @property
    def who(self) -> str:
        return self._get_chat_name()

    @property
    def group_chat_id(self) -> str:
        return group_chat_id(getattr(self.root, "control", None))

    def _get_chat_name(self, deadline=None) -> str:
        getter = getattr(self.root, "get_current_chat_name", None)
        if getter is not None:
            try:
                if deadline is None or not getattr(self.root, "_deadline_chat_title", False):
                    current = getter() or ""
                else:
                    current = getter(deadline=deadline) or ""
                if current:
                    return str(current).strip()
            except Exception:
                pass
        # 独立聊天窗口没有 get_current_chat_name()，但其顶层窗口包装器
        # 暴露了 who。旧逻辑直接返回空串，导致所有私聊来信 sender=''。
        try:
            current = getattr(self.root, "who", "") or ""
            if current:
                return str(current).splitlines()[0].strip()
        except Exception:
            pass
        return ""

    def get_info(self) -> dict[str, Any]:
        return {"chat_name": self.who, "exists": self.exists()}

    def _activate_editbox(self) -> bool:
        inp = self.input_control
        deadline = current_ui_deadline()
        if inp is None or (deadline is not None and time.monotonic() >= deadline):
            return False
        check_emergency_stop()
        inp.Click(simulateMove=False, waitTime=0)
        return True

    @uilock
    def clear_edit(self) -> WxResponse:
        """清空输入框。"""
        self.refresh()
        if not self._activate_editbox():
            return WxResponse.failure("输入框不存在")
        inp = self.input_control
        if inp is None:
            return WxResponse.failure("输入框不存在")
        check_emergency_stop()
        inp.SendKeys("{Ctrl}a", waitTime=0)
        check_emergency_stop()
        inp.SendKeys("{BACK}", waitTime=0)
        deadline = deadline_after(0.6)
        while True:
            check_emergency_stop()
            ok, value = self._read_edit_text_strict()
            if ok and value == "":
                return WxResponse.success()
            if time.monotonic() >= deadline:
                return WxResponse.failure("未确认输入框已清空")
            poll_wait(deadline, 0.03)

    def _read_edit_text_strict(self) -> tuple[bool, str]:
        try:
            value = self.input_control.GetValuePattern().Value
            return (True, value) if isinstance(value, str) else (False, "")
        except Exception:
            return False, ""

    def get_edit_text(self) -> str:
        return self._read_edit_text_strict()[1]

    _send_unconfirmed = staticmethod(_send_unconfirmed)

    def _confirm_send(
        self, *, timeout: float = 5.0, files: bool = False, button=None, deadline=None,
        generation=None, evidence=None,
    ) -> WxResponse:
        """Confirm the submitted draft within its chat generation and time budget."""
        started = time.monotonic()
        end = deadline_after(timeout, deadline)
        confirmed = False
        try:
            while time.monotonic() < end:
                check_emergency_stop()
                if generation is not None and self._control_generation(end) != generation:
                    break
                if evidence is not None:
                    complete = evidence()
                else:
                    complete = not files and self._read_edit_text_strict() == (True, "")
                    if not complete:
                        try:
                            btn = self.send_button if button is None else button
                            complete = btn is not None and btn.IsEnabled is False
                        except Exception:
                            pass
                if complete and time.monotonic() < end:
                    confirmed = True
                    return WxResponse.success()
                poll_wait(end)
            return _send_unconfirmed()
        finally:
            wxlog.debug("微信发送确认", extra={
                "event": "mabowx.send_confirm",
                "send_confirm_ms": round((time.monotonic() - started) * 1000, 1),
                "outcome": "confirmed" if confirmed else "send_unconfirmed",
            })

    def wait_quote_context(self, timeout: float = 3.0) -> WxResponse:
        """等待微信把当前引用草稿渲染成独立 ``ReferView``。

        微信 4.x 不会把引用预览写进输入框的 ValuePattern。以输入框文本
        是否非空判断引用态，会在空正文时必然等满超时；ReferView 才是
        可直接观察的完成信号。
        """
        root_control = getattr(self.root, "control", None)
        if root_control is None:
            return WxResponse.failure("聊天窗口不存在")
        control = uia.find_descendant(
            root_control,
            control_type="CustomControl",
            class_name="mmui::ReferView",
            timeout=max(0.0, float(timeout)),
        )
        if control is None:
            return WxResponse.failure("引用状态未出现")
        try:
            name = str(getattr(control, "Name", "") or "")
        except Exception:
            name = ""
        return WxResponse.success(data={"quote_context": name})

    def _paste_edit_text(
        self,
        text: str,
        *,
        verify: bool = True,
        replace: bool = False,
        verify_contains: bool = False,
    ) -> WxResponse:
        """在已刷新控件上粘贴文本；可用 Ctrl+A 原子替换现有内容。"""
        if not self._activate_editbox():
            return WxResponse.failure("输入框不存在")
        inp = getattr(self, "_input", None)
        if inp is None:
            inp = self.input_control
        if inp is None:
            return WxResponse.failure("输入框不存在")
        if replace:
            check_emergency_stop()
            inp.SendKeys("{Ctrl}a", waitTime=0.02)
        set_text(text)
        check_emergency_stop()
        deadline = current_ui_deadline()
        if deadline is not None and time.monotonic() >= deadline:
            return WxResponse.failure("文本粘贴准备超时")
        inp.SendKeys("{Ctrl}v", waitTime=0)
        if not verify:
            return WxResponse.success()
        deadline = deadline_after(0.8)
        actual = self.get_edit_text()
        matched = _edit_text_matches(actual, text, contains=verify_contains)
        while not matched and time.monotonic() < deadline:
            check_emergency_stop()
            poll_wait(deadline, 0.02)
            actual = self.get_edit_text()
            matched = _edit_text_matches(actual, text, contains=verify_contains)
        wxlog.debug(
            "输入框校验: "
            f"actual={actual!r} matched={matched}"
        )
        if not matched:
            return WxResponse.failure(
                f"输入框内容校验失败: actual={actual!r}"
            )
        return WxResponse.success()

    @uilock
    def set_edit_text(self, text: str, verify: bool = True) -> WxResponse:
        """把文本可靠地写入输入框，并校验正文。"""
        self.refresh()
        return self._paste_edit_text(text, verify=verify)

    @uilock
    def append_edit_text(self, text: str, verify: bool = True) -> WxResponse:
        """在当前输入框/富文本上下文末尾追加文本。"""
        if not text:
            return WxResponse.success()
        self.refresh()
        # 不能先读取 current 再把 current + text 整段粘贴回去：粘贴动作
        # 本身就是追加，那样会重复已有草稿。引用预览和 @ 对象还可能是
        # ValuePattern 不完整表达的富文本，只验证新增正文确实出现即可。
        return self._paste_edit_text(
            text,
            verify=verify,
            verify_contains=True,
        )

    @uilock
    def append_quote_text(self, text: str, verify: bool = True) -> WxResponse:
        """在已经建立并聚焦的引用上下文中快速追加正文。

        ``select_option('引用')`` 会把焦点直接交给输入框。沿用这一
        交互，复用缓存控件并直接粘贴，避免再次刷新三类控件、点击输入框
        和等待固定的键盘间隔；SendKeys 会自行恢复输入框焦点。
        """
        if not text:
            return WxResponse.success()
        inp = self._input
        if inp is None:
            return self.append_edit_text(text, verify=verify)
        try:
            # SendKeys 自身会 SetFocus；quote() 外层持有同一 UI 锁，而且刚
            # 用 ReferView 校验过当前聊天，因此无需再做 Exists/焦点查询。
            set_text(text)
            check_emergency_stop()
            inp.SendKeys("{Ctrl}v", waitTime=0.02)
        except Exception as exc:
            return WxResponse.error(f"引用正文写入失败: {exc}")
        if not verify:
            return WxResponse.success()

        deadline = deadline_after(0.5)
        actual = self.get_edit_text()
        while not _edit_text_matches(actual, text, contains=True) and time.monotonic() < deadline:
            check_emergency_stop()
            poll_wait(deadline, 0.02)
            actual = self.get_edit_text()
        if not _edit_text_matches(actual, text, contains=True):
            return WxResponse.failure(f"引用正文写入校验失败: actual={actual!r}")
        wxlog.debug(f"引用正文校验: actual={actual!r}")
        return WxResponse.success()

    @uilock
    def send_quote_input(
        self,
        expected_text: str,
        completion_timeout: float = 0.5,
    ) -> WxResponse:
        """快速提交已聚焦的引用正文，并用输入框变化做短确认。"""
        expected_text = str(expected_text or "").strip()
        if not expected_text:
            return WxResponse.failure("引用回复内容不能为空")

        inp = self._input
        if inp is None:
            return self.send_current_input()

        button = self._send_btn
        if button is None:
            button = self.send_button
        try:
            if button is None or not button.IsEnabled:
                return WxResponse.failure("发送按钮未启用")
        except Exception:
            return WxResponse.failure("发送按钮状态不可用")

        try:
            # 引用菜单和粘贴均已把输入框置于焦点；直接按回车，避免普通
            # 路径再次 refresh + Click。SendKeys 自身仍会 SetFocus 兜底。
            check_emergency_stop()
            inp.SendKeys("{Enter}", waitTime=0.02)
        except Exception as exc:
            return WxResponse.error(f"引用回复回车发送失败: {exc}")

        response = self._confirm_send(timeout=completion_timeout, button=button)
        if response:
            self._mark_sent_text(expected_text)
        return response

    @uilock
    def send_current_input(self) -> WxResponse:
        """发送输入框当前内容（不清理、不覆盖）。"""
        self.refresh()
        sent_text = self.get_edit_text().strip()
        if not sent_text:
            return WxResponse.failure("输入框为空")
        if not self._wait_send_button_enabled():
            return WxResponse.failure("发送按钮未启用")
        response = self._click_send()
        if not response.is_success:
            return response
        response = self._confirm_send()
        if response:
            self._mark_sent_text(sent_text)
        return response

    def _mark_sent_text(self, text: str) -> tuple[float | None, float] | None:
        if text:
            with self._sent_marks_lock:
                previous = self._sent_texts.get(text)
                marked_at = time.time()
                self._sent_texts[text] = marked_at
            return previous, marked_at
        return None

    def _restore_sent_text_mark(self, text: str, mark: tuple[float | None, float]) -> None:
        previous, marked_at = mark
        with self._sent_marks_lock:
            if self._sent_texts.get(text) == marked_at:
                if previous is None:
                    self._sent_texts.pop(text, None)
                else:
                    self._sent_texts[text] = previous

    def _mark_sent_files(self, paths) -> None:
        with self._sent_marks_lock:
            for path in paths:
                self._sent_filenames[Path(path).name] = time.time()

    def _prune_sent_marks(self) -> None:
        now = time.time()
        with self._sent_marks_lock:
            self._sent_texts = {k: v for k, v in self._sent_texts.items() if now - v < 300}
            self._sent_filenames = {k: v for k, v in self._sent_filenames.items() if now - v < 300}

    def _wait_send_button_enabled(self, timeout: float = 3.0) -> bool:
        deadline = deadline_after(timeout)
        while time.monotonic() < deadline:
            check_emergency_stop()
            btn = self.send_button
            if btn is not None:
                try:
                    if btn.IsEnabled:
                        return True
                except Exception:
                    pass
            poll_wait(deadline, 0.02)
        return False

    def _click_send(self, *, button=None) -> WxResponse:
        """按回车直接发送；输入框不可用时才回退点击发送按钮。"""
        inp = self._input
        if inp is not None and button is None:
            try:
                check_emergency_stop()
                inp.SendKeys("{Enter}", waitTime=0)
                wxlog.debug("已按回车发送")
                return WxResponse.success()
            except EmergencyStopError:
                raise
            except Exception as exc:
                wxlog.warning(f"回车发送结果不明: {exc}")
                return self._send_unconfirmed()
        btn = self.send_button if button is None else button
        if btn is None:
            wxlog.warning("未找到发送按钮")
            return WxResponse.failure("未找到发送按钮")
        if not btn.IsEnabled:
            wxlog.warning("发送按钮不可用")
            return WxResponse.failure("发送按钮不可用")
        wxlog.log_control("点击发送按钮", btn, level="debug")
        check_emergency_stop()
        try:
            btn.Click(simulateMove=False, waitTime=0)
        except EmergencyStopError:
            raise
        except Exception as exc:
            wxlog.warning(f"点击发送结果不明: {exc}")
            return self._send_unconfirmed()
        wxlog.debug("发送按钮已点击")
        return WxResponse.success()

    def _prepare_text_with_mentions(self, msg: str, at: str | list[str]) -> WxResponse:
        response = self.clear_edit()
        if not response:
            return response
        response = self.input_at(at, exact=True, verify=True)
        if not response:
            return response
        members = list(response["data"]["mentioned_users"])
        mentions = self.get_edit_text()
        object_count = mentions.count(MENTION_OBJECT_CHARACTER)
        if object_count != len(members) or mentions.strip(MENTION_OBJECT_CHARACTER + " \u2005\u00a0"):
            return WxResponse.failure("发送前未能验证 @ 对象")
        response = self._paste_edit_text(f" {msg}", verify=False)
        if not response:
            return response

        expected = mentions + " " + msg
        deadline = deadline_after(0.5)
        while not _edit_text_matches(self.get_edit_text(), expected, contains=False):
            check_emergency_stop()
            if time.monotonic() >= deadline:
                return WxResponse.failure("发送前未能验证 @ 对象及正文")
            poll_wait(deadline, 0.02)
        if not self._wait_send_button_enabled():
            return WxResponse.failure("带 @ 的消息草稿未启用发送按钮")
        return WxResponse.success(data={
            "mentioned_users": members,
            "verified_mention_objects": object_count,
        })

    @uilock(budget=15.0)
    def send_text(
        self,
        msg: str,
        clear: bool = True,
        at: str | list[str] | None = None,
        *, deadline: float | None = None,
    ) -> WxResponse:
        """发送文本消息。"""
        if deadline is not None and time.monotonic() >= deadline:
            return WxResponse.failure("发送准备超时")
        if not msg:
            return WxResponse.failure("消息内容不能为空")
        self.refresh()
        generation = getattr(self, "_control_cache_key", None)

        mention_data = {}
        # 正文里已有占位符时，草稿中的富文本对象数量无法用于验证 @。
        if at and MENTION_OBJECT_CHARACTER not in msg:
            try:
                prepared = self._prepare_text_with_mentions(msg, at)
            except Exception as exc:
                prepared = WxResponse.failure(f"微信 @ 草稿准备失败: {exc}")
            if prepared:
                mention_data = prepared["data"]
            else:
                wxlog.warning(f"改为发送普通文本: {prepared['message']}")
                # 仅在弹窗确实存在时按 Esc，避免隐藏微信窗口。
                try:
                    if self._wait_mention_popup(timeout=0) is not None:
                        check_emergency_stop()
                        self.input_control.SendKeys("{Esc}", waitTime=0.03)
                except Exception as exc:
                    wxlog.debug(f"检查或关闭 @ 弹窗失败: {exc}")
                response = self.clear_edit()
                if not response:
                    return response

        if not mention_data:
            # 普通文本可在一次焦点事务中 Ctrl+A + 粘贴完成替换。旧流程
            # 先 clear_edit 再 set_edit_text，会重复刷新控件和激活输入框，
            # 每段回复额外消耗约一秒。粘贴后的精确校验仍阻止错发。
            response = self._paste_edit_text(msg, verify=True, replace=True)
            if not response:
                return response
            if not self._wait_send_button_enabled():
                return WxResponse.failure("发送按钮未启用")

        if deadline is not None and time.monotonic() >= deadline:
            return WxResponse.failure("发送准备超时")
        if generation is not None and self._control_generation(deadline) != generation:
            return WxResponse.failure("文本发送前聊天窗口发生变化")
        mark = self._mark_sent_text(msg)
        confirmed = False
        try:
            response = self._click_send()
            if not response.is_success:
                return response
            response = self._confirm_send(deadline=deadline, generation=generation)
            confirmed = bool(response)
            if not confirmed:
                return response
        finally:
            if mark is not None and not confirmed:
                self._restore_sent_text_mark(msg, mark)
        if not clear and (deadline is None or time.monotonic() < deadline):
            self.set_edit_text(msg, verify=False)
        return WxResponse.success(data=mention_data)
