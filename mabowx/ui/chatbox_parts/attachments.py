"""Prepare and send attachment drafts, including the native dialog fallback."""

from __future__ import annotations

import time
from threading import Lock
from pathlib import Path

from mabowx.core import uia, win32
from mabowx.core.clipboard import set_files, set_text
from mabowx.core.locks import (
    check_emergency_stop,
    deadline_after,
    EmergencyStopError,
    poll_wait,
    ui_transaction, interruptible_sleep, UITransactionTimeout,
)
from mabowx.core.selectors import runtime_selector
from mabowx.core.win32 import (
    enum_windows_by_pid,
    force_foreground,
    get_foreground_window,
    get_window_owner,
    post_close_message,
)
from mabowx.logger import wxlog
from mabowx.param import WxResponse

from ..component import wait_popup_closed
from .attachment_receipt import Attachment, Receipt, preparation_failure, read_tail, rejection_dialog, result
from .controls import _prune_chat_lists
from .mentions import MENTION_OBJECT_CHARACTER


MERGE_PHOTO_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".jfif", ".bmp"})
MERGE_PHOTO_MIN_COUNT = 3
UIA_TOGGLE_STATE_ON = 1


_inflight_lock = Lock()
_inflight_chats = set()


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
        self, paths, *, generation, require_photo_merge: bool, deadline: float, allow_dialog: bool = False,
    ) -> WxResponse:
        if time.monotonic() >= deadline:
            return WxResponse.failure("发送准备超时")
        self.refresh()
        if generation != self._control_cache_key:
            return WxResponse.failure("发送准备期间聊天窗口发生变化")
        if not uia.control_is_live(getattr(self.root, "control", None)):
            return WxResponse.failure("聊天窗口不存在")
        response = self.clear_edit()
        if not response and response["data"].get("error_code") == "input_unavailable":
            # WeChat may only expose the composer after the chat is brought forward.
            # No attachment has been pasted or submitted at this point.
            recover_end = deadline_after(2.0, deadline)
            if self._control_generation(recover_end) == generation and time.monotonic() < recover_end:
                check_emergency_stop()
                force_foreground(generation[0])
                self.refresh(force=True, deadline=recover_end)
                while time.monotonic() < recover_end and self._control_generation(recover_end) == generation:
                    if self._find_edit(deadline=recover_end) is not None:
                        response = self.clear_edit()
                        break
                    poll_wait(recover_end)
        if not response:
            return WxResponse.failure(f"无法清除输入框内容: {response['message']}")
        if not self._activate_editbox():
            return WxResponse.failure("输入框不存在")
        prepare_end = deadline_after(4.0, deadline)
        baseline_text, baseline_enabled = self._attachment_draft()
        while baseline_text != (True, "") or baseline_enabled is True:
            if time.monotonic() >= prepare_end:
                return WxResponse.failure("未能确认文件粘贴前草稿为空")
            poll_wait(prepare_end)
            baseline_text, baseline_enabled = self._attachment_draft()
        inp = self.input_control
        if inp is None or generation != self._control_cache_key or time.monotonic() >= prepare_end:
            return WxResponse.failure("文件粘贴前输入框不可用")
        if rejection_dialog(self, prepare_end):
            return WxResponse.failure("发送前已存在拒发弹窗")
        try:
            set_files([str(path) for path in paths])
        except Exception as exc:
            return WxResponse.error(f"设置文件剪贴板失败: {exc}")
        if self._control_generation(deadline) != generation or time.monotonic() >= deadline:
            return WxResponse.failure("文件粘贴前目标窗口发生变化或已超时")
        check_emergency_stop()
        inp.SendKeys("{Ctrl}v", waitTime=0)

        paste_end = deadline_after(4.0, deadline)
        next_popup_probe = time.monotonic()
        observed_attachment = False
        while time.monotonic() < paste_end:
            draft, enabled = self._attachment_draft()
            if generation != self._control_cache_key:
                return WxResponse.failure("文件粘贴期间聊天窗口发生变化")
            if time.monotonic() >= next_popup_probe:
                if rejection_dialog(self, paste_end):
                    return result("wechat_rejected", code="wechat_rejected")
                next_popup_probe = time.monotonic() + 0.25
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
                return self._submit_file_dialog(paths[0], generation, deadline)
            return WxResponse.failure("文件粘贴后未确认附件草稿可发送")

        if require_photo_merge or sum(p.suffix.lower() in MERGE_PHOTO_SUFFIXES for p in paths) >= MERGE_PHOTO_MIN_COUNT:
            response = self._enable_photo_merge(
                required=require_photo_merge, deadline=deadline_after(2, deadline), generation=generation,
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
        baseline = read_tail(self)
        while baseline is None and time.monotonic() < deadline:
            if self._control_generation(deadline) != generation:
                return WxResponse.failure("文件发送前聊天窗口发生变化")
            poll_wait(deadline)
            baseline = read_tail(self)
        if baseline is None:
            return WxResponse.failure("提交前无法读取聊天列表")
        if rejection_dialog(self, deadline):
            return result("wechat_rejected", code="wechat_rejected")
        if self._control_generation(deadline) != generation or time.monotonic() >= deadline:
            return WxResponse.failure("文件发送前聊天窗口发生变化或已超时")
        response = self._click_send(button=button)
        if not response and not response["data"].get("send_unconfirmed"):
            return response
        return generation, baseline

    def send_files(self, filepaths, *, require_photo_merge=False, deadline=None, expected_generation=None):
        try:
            paths = tuple(Path(path) for path in filepaths)
            chat_id = ""
            if any(p.suffix.lower() == ".gif" for p in paths):
                with ui_transaction(deadline=deadline_after(15, deadline)):
                    generation = self._control_generation(deadline)
                    if expected_generation is None:
                        expected_generation = generation
                    chat_id = self.group_chat_id
        except EmergencyStopError:
            raise
        except Exception as exc:
            return result("failed", code="send_failed", message=str(exc))
        response = self._prepare_attachment_paths(
            paths, require_photo_merge=require_photo_merge, deadline=deadline,
            expected_generation=expected_generation,
        )
        if response and chat_id:
            try:
                with ui_transaction(deadline=deadline_after(0.5, deadline)):
                    if self._control_generation(deadline) == expected_generation and self.group_chat_id == chat_id:
                        response["data"]["chat_id"] = chat_id
            except EmergencyStopError:
                raise
            except Exception as exc:
                wxlog.debug(f"无法复核附件群标识: {exc}")
        return response

    def send_file(self, filepath: str | Path, *, deadline=None) -> WxResponse:
        return self._prepare_attachment_paths(
            (filepath,), require_photo_merge=False, deadline=deadline, allow_dialog=True,
        )

    def _send_file_via_dialog(self, path: Path, *, deadline=None) -> WxResponse:
        return self._prepare_attachment_paths(
            (path,), require_photo_merge=False, deadline=deadline, dialog_only=True,
        )

    def _prepare_attachment_paths(
        self, filepaths, *, require_photo_merge, deadline, allow_dialog=False,
        dialog_only=False, expected_generation=None,
    ):
        outer = deadline_after(float("inf"), deadline)
        prepare_end = deadline_after(15, outer)
        inflight = None
        receipt = None
        try:
            paths = [Path(path) for path in filepaths]
            if not paths or not all(path.is_file() for path in paths):
                return result("failed", code="send_failed", message="文件列表为空或路径不存在")
            items = [Attachment.read(path, prepare_end) for path in paths]
            with ui_transaction(deadline=prepare_end):
                generation = self._control_generation(prepare_end)
                if (not all(generation) or not isinstance(generation[2], tuple)
                        or (expected_generation is not None and generation != expected_generation)):
                    return result("failed", code="send_failed", message="无法确认目标聊天窗口")
                with _inflight_lock:
                    if generation in _inflight_chats:
                        return result("failed", code="send_failed", message="此聊天仍有附件等待确认")
                    _inflight_chats.add(generation)
                    inflight = generation
                if dialog_only:
                    submission = self._submit_file_dialog(paths[0], generation, prepare_end)
                else:
                    submission = self._send_attachment_paths(
                        paths, generation=generation, require_photo_merge=require_photo_merge, deadline=prepare_end,
                        allow_dialog=allow_dialog,
                    )
                if isinstance(submission, WxResponse):
                    return submission if "state" in submission["data"] else preparation_failure(submission)
                receipt = Receipt(items, *submission)
            response = self._wait_for_attachment_receipt(receipt, outer)
            data = response["data"]
            self._mark_sent_files([*data["confirmed_items"], *data.get("submitted_items", ())])
            return response
        except EmergencyStopError:
            raise
        except Exception as exc:
            if receipt is not None:
                return receipt.response()
            return result("failed", code="send_failed", message=str(exc))
        finally:
            if receipt is not None and receipt.dialog_hwnd:
                self._close_submitted_file_dialog(receipt)
            if inflight is not None:
                with _inflight_lock:
                    _inflight_chats.discard(inflight)

    def _wait_for_attachment_receipt(self, receipt, outer):
        started = time.monotonic()
        attempts = lock_timeouts = 0
        lock_wait = observation = 0.0
        # Wait for the outgoing bubble, never for transfer completion.
        end = deadline_after(4, outer)
        response = None
        while time.monotonic() < end:
            attempts += 1
            waiting = time.monotonic()
            try:
                sample_end = deadline_after(2.0, end)
                with ui_transaction(timeout=0.4, deadline=sample_end):
                    acquired = time.monotonic()
                    lock_wait += acquired - waiting
                    response = receipt.observe(self, sample_end)
                    observation += time.monotonic() - acquired
                if response is not None:
                    break
            except UITransactionTimeout:
                lock_timeouts += 1
                lock_wait += time.monotonic() - waiting
                receipt.previous.clear()
            interruptible_sleep(min(0.25, max(0, end - time.monotonic())))
        if response is None:
            response = receipt.response()
        def elapsed_ms(moment):
            return round((moment - started) * 1000, 1) if moment is not None else None

        duration = elapsed_ms(time.monotonic())
        metrics = {
            "count": len(receipt.items), "bytes": sum(item.size for item in receipt.items),
            "kinds": sorted({item.kind for item in receipt.items}),
            "videos": [{"bytes": item.size, "seconds": item.duration, **(item.video_info or {})}
                       for item in receipt.items if item.kind == "video"],
            "polls": attempts, "lock_timeouts": lock_timeouts,
            "observe_ms": round(observation * 1000, 1),
            "first_match_ms": elapsed_ms(receipt.first_match_at),
            "submitted": len(receipt.submitted), "confirmed": len(receipt.confirmed),
        }
        wxlog.info("微信附件提交回执", extra={
            "event": "mabowx.send_confirm", "outcome": response["data"]["state"],
            "send_confirm_ms": duration, "lock_wait_ms": round(lock_wait * 1000, 1),
            "attachment_metrics": metrics,
        })
        return response

    def _close_submitted_file_dialog(self, receipt):
        """Clean up only the exact file picker still open after an uncertain Enter."""
        hwnd = receipt.dialog_hwnd
        try:
            with ui_transaction(timeout=0.2, deadline=deadline_after(0.4)):
                info = win32.get_window_info(hwnd)
                if (info is None or info.pid != self.root.pid or info.class_name != "#32770"
                        or get_window_owner(hwnd) != receipt.generation[0]
                        or self._control_generation() != receipt.generation):
                    return
                control = uia.control_from_handle(hwnd)
                if receipt.dialog_rid and tuple(control.GetRuntimeId()) == receipt.dialog_rid:
                    post_close_message(hwnd, {"#32770"})
        except Exception as exc:
            wxlog.debug(f"文件对话框清理未确认: hwnd={hwnd} error={exc}")

    def _submit_file_dialog(self, path, generation, deadline):
        """Only Enter submits. Its receipt is observed after releasing the UI lock."""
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
                    and owner and get_window_owner(w.hwnd) == owner]

        try:
            previous = {w.hwnd for w in enum_windows_by_pid(pid) if w.class_name == "#32770"}
            check_emergency_stop()
            if time.monotonic() >= deadline:
                return WxResponse.failure("打开文件对话框超时")
            if (rejection_dialog(self, deadline) or self._control_generation(deadline) != generation
                    or time.monotonic() >= deadline):
                return WxResponse.failure("文件对话框打开前窗口不可用")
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
            try:
                dialog_rid = tuple(dialog.GetRuntimeId())
            except Exception:
                dialog_rid = ()
            set_text(str(path))
            for keys in ("{Ctrl}v", "{Enter}"):
                if get_foreground_window() != hwnd or dialog.ProcessId != pid:
                    return WxResponse.failure("文件对话框已失去焦点")
                check_emergency_stop()
                if time.monotonic() >= deadline:
                    return WxResponse.failure("选择文件超时")
                if self._control_generation(deadline) != generation:
                    return WxResponse.failure("选择文件期间目标聊天发生变化")
                if keys == "{Enter}":
                    baseline = read_tail(self)
                    if baseline is None:
                        return WxResponse.failure("提交前无法读取聊天列表")
                    if (self._control_generation(deadline) != generation or get_foreground_window() != hwnd
                            or get_window_owner(hwnd) != owner or time.monotonic() >= deadline):
                        return WxResponse.failure("文件对话框提交前无法确认窗口")
                submitted = keys == "{Enter}"
                dialog.SendKeys(keys, waitTime=0)
            return generation, baseline, hwnd, dialog_rid
        except EmergencyStopError:
            raise
        except Exception as exc:
            if submitted:
                return generation, baseline, hwnd, dialog_rid
            return WxResponse.failure(f"文件对话框操作失败: {exc}")
        finally:
            if opening and owner and not submitted:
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
