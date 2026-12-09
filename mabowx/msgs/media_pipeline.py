"""Run ordered media actions, retrieve their clipboard paths and publish files."""

from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Callable

from mabowx.core import uia
from mabowx.core.clipboard import ClipboardBusyError, ClipboardTransaction, clear, clipboard_transaction, read_files
from mabowx.core.locks import EmergencyStopError, check_emergency_stop, deadline_after, poll_wait, ui_transaction
from mabowx.core.win32 import force_foreground, get_foreground_window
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
            strict_clipboard=strict_clipboard,
        )

    if dir_path is not None:
        return _download_media(message, read_source, dir_path, deadline=deadline)
    return read_source()


def _read_preview_source(message, *, deadline, timeout, already_clicked, open_preview,
                         retry_click, baseline_preview_hwnds, strict_clipboard=False):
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
                _click_media_target(message, deadline, before_click=record_dispatch)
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
        if strict_clipboard:
            return _read_open_preview(message, preview, pid, deadline, strict_clipboard=True)
        return _read_open_preview(message, preview, pid, deadline)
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


def _read_open_preview(message, preview, pid, deadline, *, strict_clipboard=False):
    try:
        media_event("validate_preview_origin")
        validate_origin = getattr(message, "validate_dispatched_media_origin", None)
        if callable(validate_origin):
            validate_origin()
        preview_hwnd = int(getattr(preview, "NativeWindowHandle", 0) or 0)

        # WeChat 4.x exposes media copying through the preview toolbar's
        # “更多” popup. The popup is a top-level mmui::XMenu whose native owner
        # remains the preview HWND; it is not a descendant of PreviewWindow and
        # it never becomes the Win32 foreground window. Prefer that proven
        # route before retaining the older preview right-click fallback.
        clipboard_options = {}
        if strict_clipboard:
            if not pid:
                raise MediaIdentityError("图片预取缺少剪贴板来源进程")
            clipboard_options = {"mode": "strict", "timeout": 0.2, "guard_changes": True, "copy_owner_pid": pid}
        with clipboard_transaction(preserve=True, **clipboard_options) as tx:
            more_deadline = min(
                deadline,
                time.monotonic() + min(10.0, max(2.0, (deadline - time.monotonic()) * 0.5)),
            )
            media_event("copy_more_menu", preview_hwnd=preview_hwnd)
            try:
                return _copy_media_from_preview_more_menu(
                    message,
                    preview,
                    preview_hwnd=preview_hwnd,
                    expected_pid=pid,
                    deadline=more_deadline,
                    tx=tx,
                )
            except MediaIdentityError:
                raise
            except ClipboardBusyError:
                if strict_clipboard:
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
                if not strict_clipboard:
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
                    if strict_clipboard:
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
    finally:
        if not _release_preview(preview, pid):
            wxlog.warning("引用/媒体预览窗口未确认关闭；未向其他窗口发送快捷键")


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

    from mabowx.ui.component import managed_menu

    if not _preview_identity_is_safe(preview, preview_hwnd, expected_pid):
        raise MediaIdentityError("媒体预览窗口身份无法确认")
    more_buttons = uia.find_controls(
        preview,
        control_type="ButtonControl",
        name="更多",
        max_results=3,
        max_nodes=500,
    )
    visible_buttons = []
    for button in more_buttons:
        try:
            rect = button.BoundingRectangle
            if (
                button.Exists(0)
                and not bool(getattr(button, "IsOffscreen", False))
                and int(rect.right) > int(rect.left)
                and int(rect.bottom) > int(rect.top)
            ):
                visible_buttons.append(button)
        except Exception:
            continue
    if len(visible_buttons) != 1:
        raise RuntimeError(f"媒体预览“更多”按钮数量异常: {len(visible_buttons)}")

    more_button = visible_buttons[0]
    last_error = ""
    while time.monotonic() < deadline:
        check_emergency_stop()
        if not _preview_identity_is_safe(preview, preview_hwnd, expected_pid):
            raise MediaIdentityError("媒体预览窗口身份在复制期间发生变化")
        if get_foreground_window() != preview_hwnd:
            if not force_foreground(preview_hwnd) or get_foreground_window() != preview_hwnd:
                raise MediaIdentityError("媒体预览窗口无法安全切到前台")

        try:
            rect = more_button.BoundingRectangle
            anchor = (
                (int(rect.left) + int(rect.right)) // 2,
                (int(rect.top) + int(rect.bottom)) // 2,
            )
        except Exception as exc:
            raise RuntimeError(f"无法定位媒体预览“更多”按钮: {exc}") from exc

        baseline_hwnds: set[int] = set()
        for existing in uia.find_top_level_controls(
            "mmui::XMenu",
            pid=expected_pid,
            max_results=10,
        ):
            try:
                hwnd = int(getattr(existing, "NativeWindowHandle", 0) or 0)
            except Exception:
                hwnd = 0
            if hwnd:
                baseline_hwnds.add(hwnd)

        if tx is None or not tx.guard_changes:
            clear()
        check_emergency_stop()
        def open_popup():
            more_button.Click(simulateMove=False, waitTime=min(0.2, max(0.0, deadline - time.monotonic())))

        with managed_menu(
            message.parent, open_popup,
            timeout=min(1.2, max(0.0, deadline - time.monotonic())),
            anchor=anchor,
            baseline_hwnds=baseline_hwnds,
            require_new=True,
            expected_owner_hwnd=preview_hwnd,
        ) as menu:
            if not _preview_identity_is_safe(preview, preview_hwnd, expected_pid):
                raise MediaIdentityError("打开复制菜单后媒体预览身份发生变化")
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
