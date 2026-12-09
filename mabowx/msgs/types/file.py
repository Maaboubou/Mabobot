"""File-card messages and their original-file clipboard route."""

from __future__ import annotations

import time
from pathlib import Path

from mabowx.core import uia
from mabowx.core.clipboard import ClipboardTransaction, clear, clipboard_transaction
from mabowx.core.locks import EmergencyStopError, check_emergency_stop, deadline_after, poll_wait, ui_transaction, uilock
from mabowx.logger import wxlog
from mabowx.param import WxParam
from mabowx.utils.media_files import require_media_budget
from mabowx.utils.tools import find_content_center

from ..base import HumanMessage
from ..identity import (
    MediaIdentityError, capture_media_row,
    control_fully_visible, control_rect, fingerprint_media_row, media_row_matches, visual_distance,
)
from ..media_pipeline import _download_media, _held_media_row, _remember_media_row, _wait_for_clipboard_file


class FileMessage(HumanMessage):
    type = "file"

    def _refresh_visible_control(self, chat_name: str = "") -> bool:
        """Scan the current chat once and require a unique file card."""
        chatbox = self.parent
        source_root = getattr(chatbox, "root", None)
        exists = getattr(source_root, "exists", None)
        if callable(exists) and not exists():
            main_root = getattr(source_root, "root", None)
            get_sub_wnd = getattr(main_root, "get_sub_wnd", None)
            if not chat_name or not callable(get_sub_wnd):
                return False
            fresh_chat = get_sub_wnd(chat_name, force_refresh=True)
            fresh_core = getattr(fresh_chat, "core", None)
            if fresh_core is None or not fresh_core.exists():
                return False
            chatbox = fresh_core.get_chatbox()
        if chat_name and str(getattr(chatbox, "who", "") or "").strip() != chat_name:
            return False
        getter = getattr(chatbox, "get_messages", None)
        if not callable(getter):
            return False
        candidates = [
            candidate for candidate in getter(resolve_group_senders=False, probe_avatar_direction=False)
            if getattr(candidate, "type", "") == self.type
            and str(getattr(candidate, "content", "") or "").strip() == self.content.strip()
        ]
        if len(candidates) > 1:
            raise MediaIdentityError("存在多个同名文件，拒绝点击", code="identity_ambiguous")
        if not candidates or not control_rect(candidates[0].control):
            return False
        self.control = candidates[0].control
        self.ui_anchor_token = getattr(candidates[0], "ui_anchor_token", None)
        self.parent = chatbox
        return True

    def _copy_path_to_clipboard(self, timeout: float = 10.0) -> str | None:
        """右键文件卡片 -> 复制，从 CF_HDROP 剪贴板读取微信本地路径。"""
        with clipboard_transaction(preserve=True) as tx:
            return self._copy_file_path(timeout, tx)

    def _copy_file_path(self, timeout: float, tx: ClipboardTransaction) -> str | None:
        from mabowx.ui.component import Menu, managed_overlay

        from mabowx.ui.chatbox import control_anchor_token

        deadline = deadline_after(timeout)
        started_at = time.monotonic()
        last_error = ""
        attempt = 0
        chat_name = str(getattr(self.parent, "who", "") or "").strip()
        anchor = getattr(self, "media_row_anchor", None)
        if anchor is not None and not anchor.unique:
            raise MediaIdentityError("文件行锚点不唯一，拒绝点击", code="identity_ambiguous")
        image = _held_media_row(self) if anchor and self._activate_source_window() else None
        trusted = image is not None
        rebound = False
        while time.monotonic() < deadline:
            check_emergency_stop()
            attempt += 1
            if not trusted or not media_row_matches(anchor, self.control, control_anchor_token(self.control)):
                with ui_transaction(deadline=deadline_after(2.0, deadline)):
                    if rebound or not self._refresh_visible_control(chat_name):
                        raise MediaIdentityError("文件消息已变化，当前可见区无法确认文件卡片")
                rebound = True
                if not self._activate_source_window():
                    raise MediaIdentityError("文件消息所属聊天窗口未能安全激活")
                token = getattr(self, "ui_anchor_token", None)
                if token is not None and token != control_anchor_token(self.control):
                    raise MediaIdentityError("文件重绑后行锚点已变化")
                try:
                    image = capture_media_row(self.control)
                except EmergencyStopError:
                    raise
                except Exception:
                    image = None
                if anchor is not None and anchor.visual is not None:
                    if image is None:
                        raise MediaIdentityError("文件重绑后无法校验截图")
                    distance, color = visual_distance(anchor.visual, fingerprint_media_row(image))
                    if distance > 12 or color > 24:
                        raise MediaIdentityError("文件重绑后截图与原行不一致")
                _remember_media_row(self, image=image)
                anchor = getattr(self, "media_row_anchor", None)
                trusted = True
                if not media_row_matches(anchor, self.control, control_anchor_token(self.control)):
                    raise MediaIdentityError("重绑后无法确认文件卡片的窗口和位置")
            if not control_fully_visible(self.control, getattr(self.parent, "message_list", None)):
                raise MediaIdentityError("文件消息未完整位于消息视口")
            point = self._bias()
            if point is None:
                point = find_content_center(self.control, image=image)
            if point is None:
                raise MediaIdentityError("无法定位文件卡片点击点")
            image = None
            require_media_budget(deadline)
            clear()
            uia.right_click_screen(*point, wait=min(0.4, max(0.0, deadline - time.monotonic())))
            poll_wait(deadline, 0.2)
            menu = Menu(
                self.parent,
                timeout=min(0.8, max(0.0, deadline - time.monotonic())),
                anchor=point,
            )
            with managed_overlay(menu):
                response = menu.select("复制")
            if not response.is_success:
                last_error = response["message"]
                wxlog.debug(f"文件菜单暂不能复制: attempt={attempt} error={last_error}")
                poll_wait(deadline, 0.2)
                continue

            # 微信写入 CF_HDROP 可能略晚于菜单关闭；短轮询比固定等待更快，
            # 同时不会把剪贴板尚未就绪误判为失败。
            clipboard_deadline = min(deadline, time.monotonic() + 1.2)
            source, last_error = _wait_for_clipboard_file(clipboard_deadline, interval=0.08, tx=tx)
            if source is not None:
                wxlog.info(
                    "文件菜单复制成功: "
                    f"attempt={attempt} elapsed={time.monotonic() - started_at:.3f}s "
                    f"name={source.name!r}"
                )
                return str(source)
            poll_wait(deadline, 0.15)

        wxlog.warning(
            "文件菜单复制超时: "
            f"attempts={attempt} elapsed={time.monotonic() - started_at:.3f}s "
            f"last_error={last_error or '未知'}"
        )
        return None

    @uilock
    def _download_source(self, timeout) -> Path:
        source = self._copy_path_to_clipboard(timeout=timeout)
        if not source:
            raise RuntimeError("获取文件路径失败，请确认微信已开启文件自动下载")
        src = Path(source)
        if not src.exists():
            raise RuntimeError(f"微信文件路径不存在: {src}")
        return src

    def download(self, dir_path: str | Path | None = None, timeout: int = 30) -> Path:
        deadline = deadline_after(timeout)
        try:
            return _download_media(
                self, lambda: self._download_source(max(0.0, deadline - time.monotonic())),
                dir_path or WxParam.DEFAULT_SAVE_PATH, deadline=deadline,
            )
        except TimeoutError:
            raise
        except OSError as exc:
            raise RuntimeError(f"复制文件失败: {exc}") from exc
