"""Run ordered media actions, retrieve their clipboard paths and publish files."""

from __future__ import annotations

import atexit
import shutil
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from PIL import Image

from mabowx.core import uia
from mabowx.core.clipboard import (
    ClipboardBusyError, ClipboardSnapshotError, ClipboardTransaction, clear, clipboard_transaction, read_files,
)
from mabowx.core.locks import EmergencyStopError, check_emergency_stop, deadline_after, poll_wait, ui_transaction
from mabowx.core.win32 import (
    enum_windows_by_pid, force_foreground, get_foreground_window, get_window_owner, post_close_message,
)
from mabowx.logger import wxlog
from mabowx.utils.media_files import commit_media_file, require_media_budget, retry_media_file_io
from mabowx.utils.tools import find_content_center

from .base import HumanMessage
from .identity import (
    MediaIdentityError, MediaRowAnchor, capture_media_row, control_fully_visible,
    control_rect, control_top_hwnd, fingerprint_media_row, media_row_matches,
    media_row_neighbors, visual_distance,
)
from .media_diagnostics import media_download_trace, media_event, media_foreground_snapshot, media_ui_snapshot
from .media_preview import _preview_baseline, _preview_identity_is_safe, _release_preview, _wait_for_media_preview


MEDIA_PREVIEW_OPEN_TIMEOUT_SEC = 6.0


def _run_ordered_media_operation(message, operation):
    return _run_media_stages(message, operation, None)


def _run_media_stages(message, operation, finish, *, deadline=None):
    """Sequence a delayed media action before entering the global UI lock."""
    with media_download_trace(message):
        media_event("queued")

        def tracked_operation():
            media_event("ui_acquired")
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("媒体操作总预算已用尽")
            return operation()

        try:
            parent = getattr(message, "parent", None)
            runner = getattr(parent, "run_ordered_media_operation", None)
            stages = getattr(parent, "_run_ordered_media_stages", None)
            if callable(stages):
                result = stages(message, tracked_operation, finish, deadline=deadline)
            else:
                if callable(runner):
                    result = runner(message, tracked_operation)
                else:
                    with ui_transaction(timeout=120.0, deadline=deadline, operation="media"):
                        result = tracked_operation()
                if finish is not None:
                    result = finish(result)
        except Exception as exc:
            media_event("failed", level="warning", error_type=type(exc).__name__, error=str(exc))
            raise
        media_event("completed")
        return result


def _download_media(message, read_source, directory, *, deadline):
    """Read the source under UI sequencing, then publish it outside the UI lock."""
    return _run_media_stages(
        message, read_source,
        lambda source: _copy_media_file(source, directory, deadline=deadline),
        deadline=deadline,
    )


def _validate_media_copy(src, temporary, source_stat, deadline):
    if temporary.stat().st_size != source_stat.st_size:
        raise OSError(f"媒体文件复制大小不一致: {src.name}")
    with src.open("rb") as original, temporary.open("rb") as staged:
        while True:
            require_media_budget(deadline)
            chunk = original.read(1024 * 1024)
            if chunk != staged.read(1024 * 1024):
                raise OSError(f"媒体文件复制内容不一致: {src.name}")
            if not chunk:
                break
    final_stat = src.stat()
    if (final_stat.st_size, final_stat.st_mtime_ns) != (source_stat.st_size, source_stat.st_mtime_ns):
        raise OSError(f"媒体文件在复制期间发生变化: {src.name}")


def _copy_media_file(src: Path, directory, *, deadline=None, verify=None) -> Path:
    deadline = deadline_after(30.0) if deadline is None else deadline
    require_media_budget(deadline)
    src = Path(src)
    target = Path(directory) / src.name if directory is not None else src
    same_path = directory is None or retry_media_file_io(lambda: src.resolve() == target.resolve(), deadline)
    if same_path:
        if verify is not None:
            retry_media_file_io(lambda: verify(src), deadline)
            require_media_budget(deadline)
        return src

    def stage(temporary):
        source_stat = src.stat()
        shutil.copy2(src, temporary)
        _validate_media_copy(src, temporary, source_stat, deadline)
        if verify is not None:
            verify(temporary)

    return commit_media_file(target, stage, deadline=deadline)


def _read_clipboard_file(tx: ClipboardTransaction | None) -> tuple[Path | None, str]:
    paths = read_files()
    if paths:
        if tx is not None:
            tx.mark_current_sequence()
        path = Path(paths[0])
        if path.exists():
            return path, ""
        return None, f"路径不存在: {path}"
    return None, ""


def _wait_for_clipboard_file(
    deadline, *, interval, tx: ClipboardTransaction | None, retry_missing=True,
) -> tuple[Path | None, str]:
    last_error = "复制后剪贴板未出现文件路径"
    while time.monotonic() < deadline:
        check_emergency_stop()
        path, error = _read_clipboard_file(tx)
        if path is not None:
            return path, ""
        if error:
            last_error = error
            if not retry_missing:
                break
        poll_wait(deadline, interval)
    return None, last_error


def download_media_via_preview(
    message: "HumanMessage",
    dir_path: str | Path | None = None,
    timeout: float = 30,
    already_clicked: bool = False,
    retry_click: Callable[[], bool] | None = None,
    baseline_preview_hwnds: set[int] | None = None,
    *,
    open_preview: Callable[[], bool] | None = None,
    strict_clipboard: bool = False,
    guarded_clipboard_mode: str | None = None,
) -> Path:
    """左键单击媒体消息打开 PreviewWindow，然后高频右键复制路径。

    微信在打开预览窗口时开始下载媒体；加载完成前右键菜单里没有
    “复制”。因此循环：右键 -> 找“复制” -> 没有就左键关闭菜单重试。
    成功返回微信本地文件路径；若指定 dir_path 则复制到该目录。
    """
    deadline = deadline_after(timeout)
    def read_source():
        return _read_preview_source(
            message, deadline=deadline, timeout=timeout, already_clicked=already_clicked,
            open_preview=open_preview, retry_click=retry_click,
            baseline_preview_hwnds=baseline_preview_hwnds,
            guarded_clipboard_mode="strict" if strict_clipboard else guarded_clipboard_mode,
        )

    if dir_path is not None:
        return _download_media(message, read_source, dir_path, deadline=deadline)
    return read_source()


def _read_preview_source(message, *, deadline, timeout, already_clicked, open_preview,
                         retry_click, baseline_preview_hwnds, guarded_clipboard_mode=None):
    invalidate = getattr(message, "_invalidate_moved_media_target", None)
    for attempt in range(2):
        try:
            return _read_preview_attempt(
                message, deadline=deadline, timeout=timeout, already_clicked=already_clicked,
                open_preview=open_preview, retry_click=retry_click,
                baseline_preview_hwnds=baseline_preview_hwnds, guarded_clipboard_mode=guarded_clipboard_mode,
            )
        except MediaIdentityError as exc:
            if (exc.code != "target_moved" or already_clicked or open_preview is not None
                    or retry_click is not None or not callable(invalidate)):
                raise
            invalidate()
            if attempt or time.monotonic() >= deadline:
                raise
            media_event("relocate_target", error_code=exc.code, reason=str(exc))
            baseline_preview_hwnds = None


def _read_preview_attempt(message, *, deadline, timeout, already_clicked, open_preview,
                          retry_click, baseline_preview_hwnds, guarded_clipboard_mode):
    from mabowx.ui.component import WeChatBrowser

    require_media_budget(deadline)
    pid = getattr(message.parent, "pid", None)
    media_event(
        "preview_baseline", download_timeout_sec=timeout,
        preview_timeout_sec=MEDIA_PREVIEW_OPEN_TIMEOUT_SEC,
        already_clicked=already_clicked, retry_enabled=retry_click is not None,
    )
    if baseline_preview_hwnds is None:
        baseline_preview_hwnds = _preview_baseline(pid)
    if baseline_preview_hwnds:
        media_event("preview_baseline_rejected", level="warning", baseline_hwnds=sorted(baseline_preview_hwnds))
        raise MediaIdentityError(
            "媒体操作开始前已有预览窗口，无法证明新预览属于当前消息"
        )

    browser_baseline = None
    previous_foreground = None
    preferred_hwnd = None
    unexpected_hwnds: set[int] = set()
    click_attempted = False

    def record_dispatch():
        nonlocal browser_baseline, previous_foreground, click_attempted
        browser_baseline = WeChatBrowser.browser_window_states()
        previous_foreground = WeChatBrowser._foreground_hwnd()
        click_attempted = True

    def detect_unexpected_browser() -> bool:
        nonlocal preferred_hwnd
        if unexpected_hwnds:
            return True
        foreground = WeChatBrowser._foreground_hwnd()
        if previous_foreground and foreground != previous_foreground:
            info = WeChatBrowser.browser_window_info(foreground)
            if info is not None and info.visible:
                unexpected_hwnds.add(info.hwnd)
                preferred_hwnd = info.hwnd
        if browser_baseline is not None:
            current = WeChatBrowser.browser_window_states() or {}
            for hwnd, (visible, _) in current.items():
                if visible and (hwnd not in browser_baseline or not browser_baseline[hwnd][0]):
                    unexpected_hwnds.add(hwnd)
        return bool(unexpected_hwnds)

    try:
        if not already_clicked:
            if open_preview is None:
                try:
                    _click_media_target(message, deadline, before_click=record_dispatch)
                except (MediaIdentityError, TimeoutError) as exc:
                    if isinstance(exc, TimeoutError) or exc.code == "target_moved":
                        click_attempted = False
                    raise
            else:
                require_media_budget(deadline)
                record_dispatch()
                if not open_preview():
                    click_attempted = False
                    reason = getattr(message, "_quote_lookup_failure", "") or "unknown"
                    raise RuntimeError(f"无法点击引用消息: {reason}")

        # 给短预算的调用留出关闭误开浏览器的时间。
        now = time.monotonic()
        cleanup_budget = min(0.5, max(0.0, deadline - now) * 0.2) if not already_clicked else 0.0
        preview_deadline = min(deadline - cleanup_budget, now + MEDIA_PREVIEW_OPEN_TIMEOUT_SEC)
        preview = _wait_for_media_preview(
            pid,
            preview_deadline,
            retry_click=retry_click,
            baseline_hwnds=baseline_preview_hwnds,
            unexpected_browser=None if already_clicked else detect_unexpected_browser,
        )
        if preview is None:
            media_event("preview_timeout_snapshot", level="warning", snapshot=media_ui_snapshot(message))
            raise MediaIdentityError("媒体预览窗口未打开", code="preview_open_timeout")
        return _read_open_preview(message, preview, pid, deadline, guarded_clipboard_mode)
    except BaseException:
        if click_attempted:
            try:
                if detect_unexpected_browser():
                    status = WeChatBrowser.cleanup_leaked_windows(
                        baseline_hwnds=None if browser_baseline is None else set(browser_baseline),
                        baseline_visible_hwnds={
                            hwnd for hwnd, (visible, _) in (browser_baseline or {}).items() if visible
                        },
                        # 已可见的浏览器以本次点击后的前台切换确认。
                        preferred_hwnd=preferred_hwnd, deadline=deadline,
                    )
                    media_event(
                        "unexpected_browser_cleanup", level="warning",
                        hwnds=sorted(unexpected_hwnds), preferred_hwnd=preferred_hwnd,
                        outcome="success" if status.is_success else "failed",
                    )
            except Exception as exc:
                media_event(
                    "unexpected_browser_cleanup", level="warning", outcome="failed",
                    hwnds=sorted(unexpected_hwnds), preferred_hwnd=preferred_hwnd,
                    error_type=type(exc).__name__, error=str(exc),
                )
        raise


def _read_open_preview(message, preview, pid, deadline, guarded_clipboard_mode=None):
    moved = False
    try:
        media_event("validate_preview_origin")
        validate_origin = getattr(message, "validate_dispatched_media_origin", None)
        if callable(validate_origin):
            validate_origin()
        require_media_budget(deadline)
        preview_hwnd = int(getattr(preview, "NativeWindowHandle", 0) or 0)

        try:
            return _copy_open_preview(message, preview, preview_hwnd, pid, deadline, guarded_clipboard_mode)
        except (ClipboardBusyError, ClipboardSnapshotError) as clipboard_error:
            if guarded_clipboard_mode is None:
                raise
            reason = "clipboard_busy" if isinstance(clipboard_error, ClipboardBusyError) else "clipboard_snapshot_unsupported"
            media_event("preview_save_as", preview_hwnd=preview_hwnd, reason=reason)
            try:
                path = _save_open_preview(message, preview, preview_hwnd, pid, deadline)
            except EmergencyStopError:
                raise
            except Exception as save_error:
                media_event("preview_save_as_failed", level="warning", error=str(save_error))
                raise clipboard_error from save_error
            message._last_media_route = "preview_save_as"
            return path
    except MediaIdentityError as exc:
        moved = exc.code == "target_moved"
        raise
    finally:
        try:
            closed = _release_preview(preview, pid)
        except Exception as exc:
            closed = False
            media_event("preview_cleanup", level="warning", error=str(exc))
        if not closed:
            wxlog.warning("引用/媒体预览窗口未确认关闭；未向其他窗口发送快捷键")
            if moved:
                raise MediaIdentityError("移动后的图片预览未确认关闭", code="preview_cleanup_failed")


def _copy_open_preview(message, preview, preview_hwnd, pid, deadline, guarded_clipboard_mode):
    # WeChat 4.x exposes media copying through the preview toolbar's
    # “更多” popup. The popup is a top-level mmui::XMenu whose native owner
    # remains the preview HWND; it is not a descendant of PreviewWindow and
    # it never becomes the Win32 foreground window. Prefer that proven
    # route before retaining the older preview right-click fallback.
    clipboard_options = {}
    if guarded_clipboard_mode is not None:
        if not pid:
            raise MediaIdentityError("图片预取缺少剪贴板来源进程")
        clipboard_options = {"mode": guarded_clipboard_mode, "timeout": 0.2, "guard_changes": True, "copy_owner_pid": pid}
    with clipboard_transaction(preserve=True, **clipboard_options) as tx:
        more_deadline = min(
            deadline,
            time.monotonic() + min(10.0, max(2.0, (deadline - time.monotonic()) * 0.5)),
        )
        media_event("copy_more_menu", preview_hwnd=preview_hwnd, guarded_clipboard_mode=guarded_clipboard_mode)
        try:
            return _copy_media_from_preview_more_menu(
                message,
                preview,
                preview_hwnd=preview_hwnd,
                expected_pid=pid,
                deadline=more_deadline,
                tx=tx,
            )
        except (MediaIdentityError, ClipboardSnapshotError, EmergencyStopError):
            raise
        except ClipboardBusyError:
            if guarded_clipboard_mode is not None:
                raise
            wxlog.warning("预览工具栏剪贴板不可用，回退预览右键")
        except Exception as exc:
            wxlog.warning(f"预览工具栏复制失败，回退预览右键: {exc}")
            media_event("copy_context_menu", level="warning", error_type=type(exc).__name__, error=str(exc))

        while time.monotonic() < deadline:
            check_emergency_stop()
            if not _preview_identity_is_safe(preview, preview_hwnd, pid):
                raise MediaIdentityError("媒体预览窗口身份在下载期间发生变化")
            rect = preview.BoundingRectangle
            center_x = int(rect.left + (rect.right - rect.left) // 2)
            center_y = int(rect.top + (rect.bottom - rect.top) * 0.55)
            if guarded_clipboard_mode is None:
                clear()
            uia.right_click_screen(center_x, center_y, wait=min(0.5, max(0.0, deadline - time.monotonic())))
            poll_wait(deadline, 0.7)
            copy_items = uia.find_controls(
                preview,
                control_type="MenuItemControl",
                name="复制",
                max_results=5,
            )
            if copy_items:
                check_emergency_stop()
                if guarded_clipboard_mode is not None:
                    tx.require_unchanged()
                copy_items[0].Click(simulateMove=False, waitTime=min(0.5, max(0.0, deadline - time.monotonic())))
                poll_wait(deadline, 0.7)
                source, _ = _read_clipboard_file(tx)
                if source is not None:
                    return source
            # 左键点击预览区域关闭右键菜单，准备下一轮重试。
            try:
                uia.click_screen(center_x, center_y, wait=min(0.3, max(0.0, deadline - time.monotonic())))
            except Exception:
                pass
            poll_wait(deadline, 0.4)
        raise RuntimeError("媒体加载完成前未能复制到路径")


def _click_media_target(message, deadline, *, before_click):
    media_event("prepare_target")
    prepare = getattr(message, "prepare_for_media_action", None)
    if callable(prepare) and not prepare():
        raise MediaIdentityError("无法确认媒体消息行")
    require_media_budget(deadline)
    prepared_point = getattr(message, "prepared_media_action_point", None)
    point = (
        prepared_point() if callable(prepared_point)
        else find_content_center(message.control) or message._bias()
    )
    if point is None:
        raise RuntimeError("无法定位媒体消息")
    prepared_click = getattr(message, "click_prepared_media", None)
    media_event(
        "dispatch_click", point=point,
        route="prepared_hwnd" if callable(prepared_click) else "screen",
        prepared_row_rect=getattr(message, "_prepared_media_row_rect", None),
    )
    before_click()
    require_media_budget(deadline)
    if callable(prepared_click):
        prepared_click(point, right=False)
        media_event("click_returned", foreground=media_foreground_snapshot())
        poll_wait(deadline, 0.6)
    else:
        uia.click_screen(*point, wait=min(0.6, max(0.0, deadline - time.monotonic())))
        media_event("click_returned", foreground=media_foreground_snapshot())


def _copy_media_from_preview_more_menu(
    message: "HumanMessage",
    preview,
    *,
    preview_hwnd: int,
    expected_pid: int | None,
    deadline: float,
    tx: ClipboardTransaction | None = None,
) -> Path:
    """Copy one previewed media file through its owner-bound “更多” menu."""

    _focus_preview(preview, preview_hwnd, expected_pid, deadline)
    more_button = _preview_more_button(preview)
    last_error = ""
    while time.monotonic() < deadline:
        _focus_preview(preview, preview_hwnd, expected_pid, deadline)
        if tx is None or not tx.guard_changes:
            clear()
        with _preview_more_menu(message, preview, preview_hwnd, expected_pid, more_button, deadline) as menu:
            if tx is not None and tx.guard_changes:
                tx.require_unchanged()
            response = menu.select("复制")
            if not response.is_success:
                last_error = response["message"]
            else:
                clipboard_deadline = min(deadline, time.monotonic() + 1.5)
                source, last_error = _wait_for_clipboard_file(
                    clipboard_deadline, interval=0.05, tx=tx, retry_missing=False,
                )
                if source is not None:
                    return source
        poll_wait(deadline, 0.2)

    raise RuntimeError(f"预览菜单获取媒体文件失败: {last_error or '超时'}")


def _visible_controls(root, control_type, **filters):
    visible = []
    for control in uia.find_controls(root, control_type=control_type, max_nodes=500, **filters):
        try:
            if control_rect(control) and not getattr(control, "IsOffscreen", False) and control.Exists(0):
                visible.append(control)
        except EmergencyStopError:
            raise
        except Exception:
            continue
    return visible


def _preview_more_button(preview):
    buttons = _visible_controls(preview, "ButtonControl", name="更多", max_results=3)
    if len(buttons) != 1:
        raise RuntimeError(f"媒体预览“更多”按钮数量异常: {len(buttons)}")
    return buttons[0]


def _focus_preview(preview, hwnd, pid, deadline):
    require_media_budget(deadline)
    if not _preview_identity_is_safe(preview, hwnd, pid):
        raise MediaIdentityError("媒体预览窗口身份已变化")
    if get_foreground_window() != hwnd:
        if not force_foreground(hwnd) or get_foreground_window() != hwnd:
            raise MediaIdentityError("媒体预览窗口无法安全切到前台")


@contextmanager
def _preview_more_menu(message, preview, hwnd, pid, more_button, deadline):
    from mabowx.ui.component import managed_menu

    left, top, right, bottom = control_rect(more_button)
    baseline = set()
    for existing in uia.find_top_level_controls("mmui::XMenu", pid=pid, max_results=10):
        try:
            baseline.add(int(existing.NativeWindowHandle or 0))
        except Exception:
            continue

    def open_popup():
        _focus_preview(preview, hwnd, pid, deadline)
        more_button.Click(simulateMove=False, waitTime=min(0.2, max(0.0, deadline - time.monotonic())))

    with managed_menu(
        message.parent, open_popup, pid=pid, timeout=min(1.2, max(0.0, deadline - time.monotonic())),
        anchor=((left + right) // 2, (top + bottom) // 2),
        baseline_hwnds=baseline, require_new=True, expected_owner_hwnd=hwnd,
    ) as menu:
        require_media_budget(deadline)
        if not _preview_identity_is_safe(preview, hwnd, pid):
            raise MediaIdentityError("打开菜单后媒体预览身份发生变化")
        yield menu


def _is_save_as(label):
    return str(label or "").strip().rstrip(".…").strip().casefold() in {
        "另存为", "图片另存为", "save as", "save image as",
    }


def _open_preview_save_dialog(message, preview, hwnd, pid, deadline):
    _focus_preview(preview, hwnd, pid, deadline)
    buttons = [button for button in _visible_controls(preview, "ButtonControl", deadline=deadline)
               if _is_save_as(button.Name)]
    if len(buttons) == 1:
        if control_top_hwnd(buttons[0]) != hwnd:
            raise MediaIdentityError("另存为按钮不属于本次预览")
        _focus_preview(preview, hwnd, pid, deadline)
        buttons[0].Click(simulateMove=False, waitTime=0)
        return True
    if buttons:
        raise MediaIdentityError("预览工具栏的另存为按钮不唯一")
    more = _visible_controls(preview, "ButtonControl", name="更多", max_results=3, deadline=deadline)
    if not more:
        return False
    if len(more) != 1:
        raise MediaIdentityError("预览工具栏的更多按钮不唯一")
    with _preview_more_menu(message, preview, hwnd, pid, more[0], deadline) as menu:
        actions = [label.strip() for label in menu.option_names if _is_save_as(label)]
        if not actions:
            return False
        if len(actions) != 1 or not menu.select(actions[0]).is_success:
            raise RuntimeError("无法安全触发预览另存为菜单项")
        return True


def _wait_for_saved_image(path, deadline):
    previous = None
    extensions = Image.registered_extensions()
    while time.monotonic() < deadline:
        check_emergency_stop()
        candidates = [entry for entry in path.parent.iterdir()
                      if entry == path or (entry.stem == path.name and entry.suffix.lower() in extensions)]
        if len(candidates) > 1:
            raise RuntimeError("预览另存为生成了多个候选文件")
        if candidates:
            candidate = candidates[0]
            try:
                stat = candidate.stat()
                sample = (candidate, stat.st_size, stat.st_mtime_ns)
                if sample == previous and stat.st_size:
                    with Image.open(candidate) as image:
                        image.load()
                    final = candidate.stat()
                    if (final.st_size, final.st_mtime_ns) == sample[1:]:
                        require_media_budget(deadline)
                        return candidate
                previous = sample
            except (OSError, ValueError):
                previous = None
        else:
            previous = None
        poll_wait(deadline, 0.1)
    raise TimeoutError("未获得写入稳定且可解码的预览图片")


def _save_open_preview(message, preview, preview_hwnd, pid, deadline):
    from mabowx.ui.components.popup_base import wait_popup_closed

    require_media_budget(deadline)
    if not pid or not _preview_identity_is_safe(preview, preview_hwnd, pid):
        raise MediaIdentityError("另存为前无法确认预览身份")
    baseline = {w.hwnd for w in enum_windows_by_pid(pid) if w.class_name == "#32770"}
    directory = Path(tempfile.mkdtemp(prefix="mabowx-preview-"))
    destination = directory / f"wechat-image-{uuid.uuid4().hex}"
    now = time.monotonic()
    save_deadline = deadline - min(0.5, max(0.0, deadline - now) * 0.2)
    action_deadline = min(save_deadline, now + 5.0)
    saved = dialog_hwnd = None
    opening = False

    def owned_dialogs():
        return [w.hwnd for w in enum_windows_by_pid(pid)
                if w.pid == pid and w.visible and w.class_name == "#32770" and w.hwnd not in baseline
                and get_window_owner(w.hwnd) == preview_hwnd]

    def require_dialog():
        require_media_budget(action_deadline)
        if (owned_dialogs() != [dialog_hwnd] or get_foreground_window() != dialog_hwnd
                or not _preview_identity_is_safe(preview, preview_hwnd, pid)):
            raise MediaIdentityError("另存为对话框失去唯一归属或前台身份")

    try:
        opening = True
        while not _open_preview_save_dialog(message, preview, preview_hwnd, pid, action_deadline):
            poll_wait(action_deadline, 0.15)
            if time.monotonic() >= action_deadline:
                raise RuntimeError("预览中没有可用的另存为入口")
        while time.monotonic() < action_deadline:
            check_emergency_stop()
            matches = owned_dialogs()
            if len(matches) > 1:
                raise MediaIdentityError("预览另存为对话框不唯一")
            if matches:
                dialog_hwnd = matches[0]
                break
            poll_wait(action_deadline, 0.05)
        if not dialog_hwnd:
            raise MediaIdentityError("没有发现本次预览所属的另存为对话框")
        dialog = uia.control_from_handle(dialog_hwnd)
        if (dialog is None or dialog.NativeWindowHandle != dialog_hwnd or dialog.ProcessId != pid
                or dialog.ClassName != "#32770" or not force_foreground(dialog_hwnd)):
            raise MediaIdentityError("无法绑定另存为对话框")
        require_dialog()
        edits = [edit for edit in _visible_controls(dialog, "EditControl", deadline=action_deadline)
                 if edit.AutomationId in {"1001", "1152"}
                 or edit.Name in {"文件名", "文件名:", "文件名(N):", "File name", "File name:"}]
        buttons = _visible_controls(dialog, "ButtonControl", automation_id="1", deadline=action_deadline)
        if (len(edits) != 1 or len(buttons) != 1
                or any(control_top_hwnd(item) != dialog_hwnd for item in (edits[0], buttons[0]))):
            raise MediaIdentityError("无法唯一确认另存为文件名和保存按钮")
        value = edits[0].GetValuePattern()
        require_dialog()
        if not value.SetValue(str(destination), waitTime=0) or value.Value != str(destination):
            raise RuntimeError("无法设置另存为文件名")
        require_dialog()
        if not buttons[0].GetInvokePattern().Invoke(waitTime=0):
            raise RuntimeError("无法提交另存为对话框")
        while dialog_hwnd in owned_dialogs():
            require_media_budget(action_deadline)
            poll_wait(action_deadline, 0.05)
        saved = _wait_for_saved_image(destination, save_deadline)
        atexit.register(shutil.rmtree, directory, ignore_errors=True)
        return saved
    finally:
        if opening and saved is None:
            try:
                matches = owned_dialogs()
                if dialog_hwnd is None and len(matches) == 1:
                    dialog_hwnd = matches[0]
                if dialog_hwnd in matches and not (
                    post_close_message(dialog_hwnd, {"#32770"})
                    and wait_popup_closed(dialog_hwnd, timeout=min(0.5, max(0.0, deadline - time.monotonic())))
                ):
                    wxlog.warning(f"预览另存为对话框关闭未确认: hwnd={dialog_hwnd}")
            except Exception as exc:
                wxlog.warning(f"预览另存为对话框清理失败: {exc}")
            shutil.rmtree(directory, ignore_errors=True)


def _held_media_row(message):
    """Return a fresh row image when the delivered card still matches."""
    from mabowx.ui.chatbox import control_anchor_token

    anchor = getattr(message, "media_row_anchor", None)
    if anchor is None or anchor.visual is None:
        return None
    try:
        if not media_row_matches(anchor, message.control, control_anchor_token(message.control)):
            return None
        if not control_fully_visible(message.control, getattr(message.parent, "message_list", None)):
            return None
        image = capture_media_row(message.control)
        distance, color = visual_distance(anchor.visual, fingerprint_media_row(image))
        if distance <= 5 and color <= 12 and media_row_matches(
            anchor, message.control, control_anchor_token(message.control),
        ):
            return image
    except EmergencyStopError:
        raise
    except Exception:
        pass
    return None


def _remember_media_row(message, *, image=None):
    from mabowx.ui.chatbox import control_anchor_token

    control = message.control
    hwnd, rect = control_top_hwnd(control), control_rect(control)
    if not hwnd or rect is None:
        return
    token = control_anchor_token(control)
    message.ui_anchor_token = token
    message.media_row_anchor = MediaRowAnchor(
        hwnd, token, rect, True, fingerprint_media_row(image) if image is not None else None,
        media_row_neighbors(control),
    )
