"""Quoted messages and resolution of quoted media."""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

from mabowx.core import uia
from mabowx.core.locks import EmergencyStopError, check_emergency_stop, current_ui_deadline, deadline_after, ui_transaction, uilock
from mabowx.logger import wxlog
from mabowx.param import WxParam
from mabowx.utils.media_files import require_media_budget
from mabowx.utils.tools import find_quote_media_center, quote_media_fallback_point

from ..base import HumanMessage
from ..identity import (
    MediaFileMismatchError, MediaIdentityError, capture_media_row,
    control_fully_visible, control_top_hwnd, fingerprint_media_row, visual_distance,
)
from ..media_pipeline import (
    _copy_media_file, _download_media, _held_media_row, _remember_media_row,
    _run_media_stages, download_media_via_preview,
)
from .file import FileMessage


QUOTE_PATTERN = re.compile(
    r"^(.*?)引用[^\S\r\n]+([^\r\n]+?)[^\S\r\n]+的消息[^\S\r\n]*[:：]\s*(.*)$",
    re.DOTALL,
)


def parse_quote_content(raw: str) -> tuple[str, str, str] | None:
    """Split at the first quote header so nested headers stay in the payload."""
    match = QUOTE_PATTERN.match(raw)
    if match is None:
        return None
    return match[1].strip(), match[2].strip(), match[3].strip()


class QuoteMessage(HumanMessage):
    type = "quote"

    def __init__(self, control=None, parent=None, *, class_name=None, raw_name=None, parsed=None) -> None:
        super().__init__(control=control, parent=parent, class_name=class_name)
        self._quote_source_chat_name = str(getattr(parent, "who", "") or "").strip()
        if parsed is None:
            raw = str(getattr(control, "Name", "") or "") if raw_name is None else raw_name
            parsed = parse_quote_content(raw) or (raw, "", "")
        self.content, self.quote_nickname, self.quote_content = parsed
        self._quote_source_chat_id = getattr(parent, "group_chat_id", "") if self.is_quote_emotion else ""
        self._quote_observed_at = time.time()

    @property
    def is_quote_emotion(self) -> bool:
        content = str(self.quote_content or "").strip()
        return bool(re.fullmatch(r"(?:\[动画表情\]|动画表情)(?:\s+\[[^\]\r\n]+\])?", content))

    @staticmethod
    def _control_is_clickable(control) -> bool:
        if control is None:
            return False
        try:
            rect = control.BoundingRectangle
            if int(rect.right - rect.left) <= 0 or int(rect.bottom - rect.top) <= 0:
                return False
            return bool(control.Exists(0))
        except Exception:
            return False

    def _same_quote(self, candidate) -> bool:
        return bool(
            getattr(candidate, "type", "") == self.type
            and getattr(candidate, "content", "") == self.content
            and getattr(candidate, "quote_nickname", "") == self.quote_nickname
            and getattr(candidate, "quote_content", "") == self.quote_content
            and (
                not getattr(self, "sender", "")
                or not getattr(candidate, "sender", "")
                or getattr(candidate, "sender", "") == self.sender
            )
        )

    def _refresh_visible_control(self, *, probe_avatar_direction: bool = True) -> bool:
        """Rebind a delayed quote download to the exact visible quote row.

        Message controls are virtualized by WeChat.  If the cached control is
        stale, bind only when the visible quote is unambiguous; choosing the
        latest similar quote could download the wrong image.
        """
        self._quote_lookup_failure = ""
        getter = getattr(self.parent, "get_messages", None)
        if not callable(getter):
            return self._control_is_clickable(self.control)
        try:
            visible = getter(resolve_group_senders=False, probe_avatar_direction=False)
            candidates = [
                candidate
                for candidate in visible
                if self._same_quote(candidate)
                and self._control_is_clickable(getattr(candidate, "control", None))
            ]
        except EmergencyStopError:
            raise
        except Exception as exc:
            self._quote_lookup_failure = f"visible_read_error:{type(exc).__name__}"
            wxlog.warning(f"刷新引用消息控件失败: {exc}")
            return False
        if not candidates:
            self._quote_lookup_failure = "quote_not_visible_or_not_clickable"
            return False

        if len(candidates) != 1:
            self._quote_lookup_failure = f"ambiguous_quote:count={len(candidates)}"
            return False
        chosen = candidates[0]
        if probe_avatar_direction:
            identified = getter(controls=[chosen.control])
            if len(identified) != 1 or not self._same_quote(identified[0]):
                self._quote_lookup_failure = "quote_identity_changed"
                return False
            chosen = identified[0]
        self.control = chosen.control
        self.parent = chosen.parent
        self.control_class_name = getattr(chosen, "control_class_name", "")
        self.direction = getattr(chosen, "direction", self.direction)
        self.ui_anchor_token = getattr(chosen, "ui_anchor_token", None)
        return True

    def _prepare_quote_row(self, *, probe_avatar_direction=True, allow_rebind=True):
        anchor = getattr(self, "media_row_anchor", None)
        if anchor is not None and not anchor.unique:
            self._quote_lookup_failure = "ambiguous_quote"
            return False, None
        expected_chat = getattr(self, "_quote_source_chat_name", "")
        if expected_chat and expected_chat != str(getattr(self.parent, "who", "") or "").strip():
            self._quote_lookup_failure = "quote_chat_changed"
            return False, None
        if anchor is not None and self._activate_source_window():
            image = _held_media_row(self)
            if image is not None:
                return True, image
        if not allow_rebind:
            self._quote_lookup_failure = "quote_row_changed"
            return False, None
        with ui_transaction(deadline=deadline_after(2.0)):
            rebound = (
                self._refresh_visible_control() if probe_avatar_direction else
                self._refresh_visible_control(probe_avatar_direction=False)
            )
        if not rebound:
            return False, None
        if not self._activate_source_window():
            raise MediaIdentityError("引用消息所属聊天窗口未能安全激活")
        from mabowx.ui.chatbox import control_anchor_token

        token = getattr(self, "ui_anchor_token", None)
        if token is not None and token != control_anchor_token(self.control):
            raise MediaIdentityError("引用消息重绑后行锚点已变化")
        try:
            image = capture_media_row(self.control)
        except EmergencyStopError:
            raise
        except Exception:
            image = None
        if anchor is not None:
            if control_top_hwnd(self.control) != anchor.hwnd:
                raise MediaIdentityError("引用消息窗口在重绑后发生变化")
            if anchor.visual is not None:
                if image is None:
                    raise MediaIdentityError("引用消息重绑后无法校验截图")
                distance, color = visual_distance(anchor.visual, fingerprint_media_row(image))
                if distance > 12 or color > 24:
                    raise MediaIdentityError("引用消息重绑后截图与原行不一致")
        _remember_media_row(self, image=image)
        return True, image

    def _quote_click_point(self, image):
        point = (
            find_quote_media_center(self.control, self.direction, image=image)
            if image is not None else find_quote_media_center(self.control, self.direction)
        )
        return point or quote_media_fallback_point(self.control, self.direction)

    @uilock
    def click_quote(self, *, allow_rebind=True) -> bool:
        """Click the verified quote row to open the media preview."""
        ready, image = self._prepare_quote_row(allow_rebind=allow_rebind)
        if not ready:
            return False
        point = self._quote_click_point(image)
        if point is None:
            self._quote_lookup_failure = "quote_click_point_unavailable"
            return False
        deadline = current_ui_deadline()
        if deadline is not None:
            require_media_budget(deadline)
        uia.click_screen(*point, wait=0.6 if deadline is None else min(0.6, max(0.0, deadline - time.monotonic())))
        return True

    def download_quote_media(
        self, dir_path: str | Path | None = None, timeout: int = 30, *, sent_gif_candidates=None,
    ) -> Path:
        """下载引用媒体；MP4 文件引用定位原文件后读取文件剪贴板。"""
        if self.is_quote_emotion:
            return self._download_quote_emoticon_unlocked(
                dir_path=dir_path, timeout=timeout, sent_gif_candidates=sent_gif_candidates,
            )
        names = [
            line.strip() for line in str(self.quote_content or "").splitlines()
            if line.strip() and line.strip().casefold() not in {
                "文件", "[文件]", "未下载", "下载", "暂停下载",
                "微信电脑版", "wechat for windows",
            }
        ]
        file_name = names[0] if len(names) == 1 else ""
        if Path(file_name).suffix.casefold() == ".mp4":
            return self._download_quote_file_unlocked(file_name, dir_path=dir_path, timeout=timeout)
        deadline = deadline_after(timeout)
        return _download_media(
            self, lambda: self._download_quote_image_unlocked(timeout=max(0.0, deadline - time.monotonic())),
            dir_path, deadline=deadline,
        )

    def _download_quote_file_unlocked(
        self, file_name: str, dir_path: str | Path | None = None, timeout: int = 30,
    ) -> Path:
        """定位并复制原文件，成功或失败都回到最新页，不重置监听基线。"""
        deadline = deadline_after(timeout)
        return _run_media_stages(
            self, lambda: self._locate_quote_file_source(file_name, dir_path, deadline),
            lambda source: _copy_media_file(*source, deadline=deadline), deadline=deadline,
        )

    def _locate_quote_file_source(self, file_name, dir_path, deadline):
        remaining = max(0.0, deadline - time.monotonic())
        read_deadline = deadline - min(1.5, remaining * 0.25)
        try:
            return self._copy_quote_file_unlocked(file_name, dir_path=dir_path, deadline=read_deadline)
        finally:
            prior_error = sys.exception()
            try:
                self.parent._return_to_latest(wait_time=0.15, deadline=deadline)
            except Exception as exc:
                if prior_error is None:
                    raise
                prior_error.add_note(f"返回最新消息失败: {exc}")

    def _copy_quote_file_unlocked(
        self, file_name: str, dir_path: str | Path | None = None, *, deadline: float,
    ) -> tuple[Path, str | Path | None]:
        """Locate the only matching original file in the source chat."""
        # Finding an absent original must not hold the global UI lock for the
        # video's full download budget (up to 120 seconds).
        lookup_deadline = min(deadline, time.monotonic() + 5.0)
        with ui_transaction(deadline=lookup_deadline):
            require_media_budget(lookup_deadline)
            if not self._locate_quote_file():
                raise MediaIdentityError("无法定位被引用的文件原消息")
        getter = getattr(self.parent, "get_messages", None)
        if not callable(getter):
            raise MediaIdentityError("文件引用所属聊天不支持重新枚举消息")
        while time.monotonic() < lookup_deadline:
            check_emergency_stop()
            candidates = [
                candidate for candidate in getter(
                    resolve_group_senders=False, probe_avatar_direction=False,
                )
                if getattr(candidate, "type", "") == "file"
                and str(getattr(candidate, "content", "")).strip().casefold() == file_name.casefold()
                and self._control_is_clickable(getattr(candidate, "control", None))
            ]
            if len(candidates) > 1:
                raise MediaIdentityError("存在多个同名文件，无法确认被引用的原文件")
            if candidates:
                candidate = candidates[0]
                # Identify only the matched file once. Polling the complete
                # page with default get_messages repeatedly right-clicked
                # every avatar while waiting for the original to appear.
                identified = getter(controls=[candidate.control])
                if len(identified) != 1 or (
                    getattr(identified[0], "type", "") != "file"
                    or str(getattr(identified[0], "content", "")).strip().casefold() != file_name.casefold()
                ):
                    raise MediaIdentityError("被引用原文件在身份校验期间发生变化")
                candidate = identified[0]
                quoted_sender = str(getattr(self, "quote_nickname", "") or "").strip()
                file_sender = str(getattr(candidate, "sender", "") or "").strip()
                if quoted_sender and file_sender and quoted_sender != file_sender:
                    raise MediaIdentityError("被引用文件的发送者与原消息不一致")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if isinstance(candidate, FileMessage) and type(candidate).download is FileMessage.download:
                    # The original has already been matched against the whole
                    # page. Reuse that proof for the file-card clipboard action.
                    try:
                        _remember_media_row(candidate, image=capture_media_row(candidate.control))
                    except EmergencyStopError:
                        raise
                    except Exception:
                        _remember_media_row(candidate)
                    return candidate._download_source(remaining), dir_path or WxParam.DEFAULT_SAVE_PATH
                return candidate.download(dir_path=dir_path, timeout=remaining), None
            time.sleep(min(0.1, max(0.0, lookup_deadline - time.monotonic())))
        raise MediaIdentityError("定位后没有找到被引用的可见文件原消息")

    def _locate_quote_file(self) -> bool:
        """通过引用卡片菜单明确定位原文，不尝试打开视频预览。"""
        from mabowx.ui.component import Menu, managed_overlay

        ready, image = self._prepare_quote_row(probe_avatar_direction=False)
        if not ready:
            return False
        point = self._quote_click_point(image)
        if point is None:
            return False
        deadline = deadline_after(1.5)
        require_media_budget(deadline)
        uia.right_click_screen(*point, wait=min(0.05, max(0.0, deadline - time.monotonic())))
        menu = Menu(self.parent, timeout=max(0.0, deadline - time.monotonic()), anchor=point)
        with managed_overlay(menu):
            return bool(menu.select("定位到原文位置").is_success)

    def download_quote_image(self, dir_path: str | Path | None = None, timeout: int = 30) -> Path:
        """保留旧公开 API；底层与引用视频共用媒体下载路径。"""
        return self.download_quote_media(dir_path=dir_path, timeout=timeout)

    def _download_quote_emoticon_unlocked(self, dir_path=None, timeout=30, *, sent_gif_candidates=None) -> Path:
        from ..emoticon import resolve_quote_emoticon
        from ..emoticon_files import emoticon_cache_dir
        from ..emoticon_identity import capture_quote_row, match_quote_emoticon

        deadline = deadline_after(timeout)

        def capture():
            chat_name = str(getattr(self.parent, "who", "") or "").strip()
            chat_id = self._quote_source_chat_id
            if (not chat_name or (self._quote_source_chat_name and chat_name != self._quote_source_chat_name)
                    or (chat_id and chat_id != getattr(self.parent, "group_chat_id", ""))):
                raise MediaIdentityError("引用表情的聊天窗口已变化")
            ready, row = self._prepare_quote_row()
            if not ready:
                raise MediaIdentityError("引用表情原消息不再唯一可见，无法核对文件")
            if (str(getattr(self.parent, "who", "") or "").strip() != chat_name
                    or (chat_id and chat_id != getattr(self.parent, "group_chat_id", ""))):
                raise MediaIdentityError("核对引用表情时聊天窗口已变化")
            if not control_fully_visible(self.control, getattr(self.parent, "message_list", None)):
                raise MediaIdentityError("引用表情原消息没有完整显示")
            # Capture before the potentially slow scan/download while the exact
            # source row is bound, visible and protected by the shared UI lock.
            if row is None:
                row = capture_quote_row(self)
            direction = self.direction
            pid = int(getattr(self.parent, "pid", 0) or getattr(self.control, "ProcessId", 0) or 0)
            return row, direction, pid, chat_name, chat_id, self.content, self.quote_nickname

        def resolve(snapshot):
            row, direction, pid, chat_name, chat_id, content, nickname = snapshot
            require_media_budget(deadline)

            def verify_thumbnail(original, remaining):
                return match_quote_emoticon(row, direction, original, timeout=remaining)

            def load_candidates(remaining, limit):
                return sent_gif_candidates(
                    chat_id=chat_id, before_timestamp=self._quote_observed_at, timeout=remaining, limit=limit,
                )

            result = resolve_quote_emoticon(
                pid=pid, content=content, quote_nickname=nickname,
                chat_name=chat_name, output_dir=emoticon_cache_dir(dir_path),
                timeout=min(60.0, max(0.0, deadline - time.monotonic())),
                verify_thumbnail=verify_thumbnail,
                chat_id=chat_id, sent_gif_candidates=load_candidates if sent_gif_candidates is not None else None,
            )
            if result.status == "visual_mismatch":
                raise MediaFileMismatchError("表情文件与当前引用缩略图不一致，已拒绝使用", code="emoticon_visual_mismatch")
            if result.status != "ready" or not result.path:
                raise MediaIdentityError(f"无法读取引用表情：{result.status}", code="emoticon_" + result.status)
            fallback = result.audit.get("fallback_outcome")
            self._last_media_verification = {
                "route": "emoticon_sent_gif" if fallback in {"exact_md5", "thumbnail_match"} else "emoticon_reference_md5",
                "verified": True, "fallback_outcome": fallback, "original_md5": result.audit.get("original_md5"),
                "resource_md5": result.resource_md5, "reference_svrid": result.svrid,
                "visual": result.audit["visual"], "candidate_path": str(result.path),
            }
            return Path(result.path)

        return _run_media_stages(self, capture, resolve, deadline=deadline)

    def _download_quote_image_unlocked(
        self,
        dir_path: str | Path | None = None,
        timeout: int = 30,
    ) -> Path:
        return download_media_via_preview(
            self,
            dir_path=dir_path,
            timeout=timeout,
            open_preview=self.click_quote,
            retry_click=lambda: self.click_quote(allow_rebind=False),
        )
