"""Prepare and send attachment drafts, including the native dialog fallback."""

from __future__ import annotations

import time
from pathlib import Path

from mabowx.core import uia
from mabowx.core.clipboard import set_files, set_text
from mabowx.core.locks import (
    check_emergency_stop,
    deadline_after,
    EmergencyStopError,
    poll_wait,
    uilock,
)
from mabowx.core.selectors import runtime_selector
from mabowx.core.win32 import (
    enum_windows_by_pid,
    force_foreground,
    get_foreground_window,
    get_window_owner,
    is_window,
    post_close_message,
)
from mabowx.logger import wxlog
from mabowx.msgs import classify, parse_content
from mabowx.param import WxResponse

from ..component import wait_popup_closed
from .controls import _prune_chat_lists
from .mentions import MENTION_OBJECT_CHARACTER


MERGE_PHOTO_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".jfif", ".bmp"})
MERGE_PHOTO_MIN_COUNT = 3
UIA_TOGGLE_STATE_ON = 1


class _AttachmentMixin:
    def _enable_photo_merge(self, *, required: bool = False, deadline=None, generation=None) -> WxResponse:
        """Confirm the merge checkbox is checked before allowing submission."""
        end = deadline_after(2.0 if deadline is None else float("inf"), deadline)
        found_label = clicked = False
        last_error = None
        while time.monotonic() < end:
            if generation is not None and self._control_generation(end) != generation:
                break
            try:
                page = getattr(self, "page", None)
                toolbar = uia.find_descendant(
                    page if page is not None else getattr(self.root, "control", None) or self.control, **runtime_selector(self.root, "chat.input_toolbar_right"),
                    timeout=0, deadline=end, search_depth=24, max_nodes=600,
                    prune=_prune_chat_lists,
                )
                label = (uia.find_descendant(
                    toolbar, control_type="TextControl", name="发送后合并展示照片",
                    timeout=0, deadline=end, search_depth=4,
                ) if toolbar is not None else None)
                if label is not None and not label.IsOffscreen:
                    found_label = True
                    checkbox = uia.find_descendant(
                        label.GetParentControl(), control_type="CheckBoxControl",
                        class_name="mmui::XCheckButton", timeout=0, deadline=end, search_depth=2,
                    )
                    if checkbox is not None and not checkbox.IsOffscreen and checkbox.IsEnabled:
                        toggle = checkbox.GetTogglePattern()
                        if toggle is not None:
                            state = toggle.ToggleState
                            if state == UIA_TOGGLE_STATE_ON and time.monotonic() < end:
                                return WxResponse.success()
                            if state == 0 and not clicked and time.monotonic() < end:
                                check_emergency_stop()
                                clicked = True
                                checkbox.Click(simulateMove=False, waitTime=0)
                elif not (required or found_label):
                    return WxResponse.success()
            except EmergencyStopError:
                raise
            except Exception as exc:
                last_error = exc
            poll_wait(end)
        if last_error is not None:
            wxlog.debug(f"读取照片合并复选框失败: {last_error}")
        return WxResponse.failure(
            "未能确认发送后合并展示照片已勾选", {"error_code": "photo_merge_unconfirmed"},
        )

    def _attachment_draft(self) -> tuple[tuple[bool, str], bool | None]:
        try:
            button = self.send_button
            enabled = bool(button.IsEnabled) if button is not None else None
        except Exception:
            enabled = None
        return self._read_edit_text_strict(), enabled

    def _send_attachment_paths(
        self, paths, *, require_photo_merge: bool, deadline: float, allow_dialog: bool = False,
    ) -> WxResponse:
        if time.monotonic() >= deadline:
            return WxResponse.failure("发送准备超时")
        self.refresh()
        generation = self._control_cache_key
        if not uia.control_is_live(getattr(self.root, "control", None)):
            return WxResponse.failure("聊天窗口不存在")
        response = self.clear_edit()
        if not response:
            return WxResponse.failure(f"无法清除输入框内容: {response['message']}")
        if not self._activate_editbox():
            return WxResponse.failure("输入框不存在")
        paste_end = deadline_after(3.0, deadline)
        baseline_text, baseline_enabled = self._attachment_draft()
        while baseline_text != (True, "") or baseline_enabled is True:
            if time.monotonic() >= paste_end:
                return WxResponse.failure("未能确认文件粘贴前草稿为空")
            poll_wait(paste_end)
            baseline_text, baseline_enabled = self._attachment_draft()
        inp = self.input_control
        if inp is None or generation != self._control_cache_key or time.monotonic() >= paste_end:
            return WxResponse.failure("文件粘贴前输入框不可用")
        try:
            set_files([str(path) for path in paths])
        except Exception as exc:
            return WxResponse.error(f"设置文件剪贴板失败: {exc}")
        if time.monotonic() >= paste_end:
            return WxResponse.failure("文件粘贴准备超时")
        check_emergency_stop()
        inp.SendKeys("{Ctrl}v", waitTime=0)

        observed_attachment = False
        while time.monotonic() < paste_end:
            draft, enabled = self._attachment_draft()
            if generation != self._control_cache_key:
                return WxResponse.failure("文件粘贴期间聊天窗口发生变化")
            has_attachment = draft[0] and (
                MENTION_OBJECT_CHARACTER in draft[1] or any(path.name in draft[1] for path in paths)
            )
            observed_attachment |= has_attachment
            if enabled is True and (baseline_enabled is False or has_attachment):
                break
            poll_wait(paste_end)
        else:
            if (allow_dialog and not observed_attachment and time.monotonic() < deadline
                    and self._attachment_draft() == ((True, ""), False)
                    and generation == self._control_cache_key):
                return self._send_file_via_dialog(paths[0], deadline=deadline)
            return WxResponse.failure("文件粘贴后未确认附件草稿可发送")

        if require_photo_merge or sum(p.suffix.lower() in MERGE_PHOTO_SUFFIXES for p in paths) >= MERGE_PHOTO_MIN_COUNT:
            response = self._enable_photo_merge(
                required=require_photo_merge, deadline=deadline, generation=generation,
            )
            if not response:
                return response
        button = self.send_button
        current = self._control_generation(deadline)
        if current != generation or time.monotonic() >= deadline:
            self._sync_control_generation(current)
            return WxResponse.failure("文件发送前聊天窗口发生变化或已超时")
        if button is None:
            return WxResponse.failure("文件发送按钮不可用")
        response = self._click_send(button=button)
        if not response:
            return response
        response = self._confirm_send(files=True, deadline=deadline, button=button, generation=generation)
        if response:
            self._mark_sent_files(paths)
            wxlog.info(f"发送文件完成: {[p.name for p in paths]}")
        return response

    @uilock(budget=15.0)
    def send_files(self, filepaths, *, require_photo_merge: bool = False, deadline=None) -> WxResponse:
        """Paste a batch as one draft, optionally requiring the merge checkbox."""
        filepaths = tuple(filepaths)
        has_gif = any(Path(path).suffix.casefold() == ".gif" for path in filepaths)
        chat_id = self.group_chat_id if has_gif else ""
        response = self._prepare_attachment_paths(
            filepaths, require_photo_merge=require_photo_merge, deadline=deadline,
        )
        if response and chat_id and self.group_chat_id == chat_id:
            response["data"]["chat_id"] = chat_id
        return response

    @uilock(budget=15.0)
    def send_file(self, filepath: str | Path, *, deadline=None) -> WxResponse:
        """Paste one file, with dialog fallback for an empty, unsubmitted draft."""
        return self._prepare_attachment_paths(
            (filepath,), require_photo_merge=False, deadline=deadline, allow_dialog=True,
        )

    def _prepare_attachment_paths(
        self, filepaths, *, require_photo_merge: bool, deadline, allow_dialog: bool = False,
    ) -> WxResponse:
        files = [(filepath, Path(filepath)) for filepath in filepaths]
        if not files:
            return WxResponse.failure("文件列表不能为空")
        for filepath, path in files:
            if not path.is_file():
                return WxResponse.failure(f"文件路径不存在: {filepath if allow_dialog else path}")
        return self._send_attachment_paths(
            [path for _, path in files],
            require_photo_merge=require_photo_merge,
            deadline=deadline if deadline is not None else deadline_after(15.0),
            allow_dialog=allow_dialog,
        )

    def _send_file_via_dialog(self, path: Path, *, deadline=None) -> WxResponse:
        """后备方案：点击“发送文件”按钮，通过 Windows 文件对话框选择。"""
        deadline = deadline if deadline is not None else deadline_after(8.0)
        generation = self._control_generation(deadline)
        baseline = self._read_control_anchor_snapshot()
        file_button = uia.find_descendant(
            self.root.control,
            control_type="ButtonControl",
            name="发送文件",
            timeout=1.0, deadline=deadline, search_depth=24, max_nodes=600, prune=_prune_chat_lists,
        )
        if file_button is None:
            return WxResponse.failure("未找到发送文件按钮")
        pid = self.root.pid
        if not pid:
            return WxResponse.failure("无法确认微信进程")
        submitted = opening = False
        hwnd = None
        owner = getattr(self.root, "HWND", None)

        def opened_dialogs():
            return [w.hwnd for w in enum_windows_by_pid(pid)
                    if w.pid == pid and w.visible and w.class_name == "#32770" and w.hwnd not in previous
                    and (not owner or get_window_owner(w.hwnd) == owner)]

        try:
            previous = {w.hwnd for w in enum_windows_by_pid(pid) if w.class_name == "#32770"}
            check_emergency_stop()
            if time.monotonic() >= deadline:
                return WxResponse.failure("打开文件对话框超时")
            opening = True
            file_button.Click(simulateMove=False, waitTime=0)
            while time.monotonic() < deadline:
                check_emergency_stop()
                matches = opened_dialogs()
                if len(matches) > 1:
                    return WxResponse.failure("文件对话框不唯一")
                if matches:
                    hwnd = matches[0]
                    break
                poll_wait(deadline)
            else:
                return WxResponse.failure("文件对话框未出现")
            dialog = uia.control_from_handle(hwnd)
            if dialog is None or dialog.ProcessId != pid or not force_foreground(hwnd):
                return WxResponse.failure("无法聚焦微信文件对话框")
            set_text(str(path))
            for keys in ("{Ctrl}v", "{Enter}"):
                if get_foreground_window() != hwnd or dialog.ProcessId != pid:
                    return WxResponse.failure("文件对话框已失去焦点")
                check_emergency_stop()
                if time.monotonic() >= deadline:
                    return WxResponse.failure("选择文件超时")
                submitted = keys == "{Enter}"
                dialog.SendKeys(keys, waitTime=0)
            while time.monotonic() < deadline:
                check_emergency_stop()
                if not is_window(hwnd) and not any(w.hwnd == hwnd for w in enum_windows_by_pid(pid)):
                    def new_file_visible():
                        current = self._read_control_anchor_snapshot()
                        old_ids = {token[0] for token in baseline}
                        return bool(baseline) and any(
                            runtime_id and not runtime_id.startswith("rect:") and runtime_id not in old_ids
                            and parse_content("file", raw_name) == path.name
                            for runtime_id, signature in current
                            for class_name, _, raw_name in [signature.partition("\x1f")]
                            if getattr(classify(None, class_name=class_name, raw_name=raw_name), "type", None) == "file"
                        )

                    response = self._confirm_send(
                        files=True, deadline=deadline, generation=generation, evidence=new_file_visible,
                    )
                    if response:
                        self._mark_sent_files([path])
                    return response
                poll_wait(deadline)
            return self._send_unconfirmed()
        except EmergencyStopError:
            raise
        except Exception as exc:
            if submitted:
                return self._send_unconfirmed()
            return WxResponse.failure(f"文件对话框操作失败: {exc}")
        finally:
            if opening and owner:
                try:
                    matches = opened_dialogs()
                    if hwnd is None and len(matches) == 1:
                        hwnd = matches[0]
                    if hwnd in matches and not (
                        post_close_message(hwnd, {"#32770"}) and wait_popup_closed(hwnd)
                    ):
                        wxlog.warning(f"文件对话框关闭未确认: hwnd={hwnd}")
                except Exception as exc:
                    wxlog.warning(f"文件对话框清理失败: {exc}")
