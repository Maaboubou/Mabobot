"""Image and emoticon messages."""

from __future__ import annotations

import time
from pathlib import Path

from mabowx.core.locks import EmergencyStopError, current_ui_deadline, deadline_after, ui_transaction
from mabowx.core.win32 import get_foreground_window, post_left_click, post_right_click
from mabowx.utils.media_files import is_media_file_lock_error, require_media_budget

from ..base import HumanMessage
from ..identity import (
    FILE_COLOR_MAX_DISTANCE, FILE_DETAIL_MAX_DISTANCE, FILE_MATCH_PROFILE, FILE_MATCH_THRESHOLDS,
    FILE_VISUAL_MAX_DISTANCE, MediaFileMismatchError, MediaIdentityError, MediaRowAnchor,
    compare_target_to_file, control_fully_visible, control_rect, control_top_hwnd,
    media_candidate_in_target_chat, media_row_matches, media_row_neighbors, select_media_candidate,
    verify_dispatched_candidate, verify_stable_candidate,
)
from ..media_diagnostics import media_event
from ..media_pipeline import _copy_media_file, _run_media_stages, download_media_via_preview


PREPARED_MEDIA_CREDENTIAL_TTL_SEC = 1.5


class ImageMessage(HumanMessage):
    type = "image"

    def _target_identity(self):
        target = getattr(self, "media_target_identity", None)
        if target is not None:
            return target
        reason = str(getattr(self, "media_target_error", "") or "").strip()
        if reason:
            raise MediaIdentityError(f"接收时图片身份快照失败: {reason}")
        raise MediaIdentityError(
            "图片消息没有监听阶段生成的身份快照，拒绝对缓存 UIA 控件执行点击"
        )

    def _fresh_visible_messages(self) -> list:
        getter = getattr(self.parent, "get_messages", None)
        if not callable(getter):
            raise MediaIdentityError("图片所属聊天不支持重新枚举消息")
        try:
            return getter(resolve_group_senders=False, probe_avatar_direction=False, _require_complete=True) or []
        except EmergencyStopError:
            raise
        except TypeError:
            return list(getter() or [])
        except Exception as exc:
            raise MediaIdentityError(f"重新枚举图片消息失败: {exc}") from exc

    def _bind_fresh_candidate(self):
        target = self._target_identity()
        current_chat = str(getattr(self.parent, "who", "") or "").strip()
        if not target.window_runtime_id or not target.chat_hwnd:
            raise MediaIdentityError("缺少接收时的图片聊天窗口代次")
        if not target.chat_name or current_chat != target.chat_name:
            raise MediaIdentityError(
                f"聊天窗口已从 {target.chat_name!r} 变为 {current_chat!r}"
            )
        visible = self._fresh_visible_messages()
        frame = getattr(visible, "frame", None)
        candidate = select_media_candidate(target, visible, capture=frame.media_visual if frame else None)
        self.control = candidate.control
        self.parent = candidate.parent
        self.control_class_name = getattr(candidate, "control_class_name", "")
        self.direction = target.direction or getattr(candidate, "direction", self.direction)
        return candidate

    def _invalidate_moved_media_target(self):
        self._prepared_media_point = None
        self._prepared_media_row_rect = None
        self._prepared_media_at = 0.0
        self.media_row_anchor = None

    def prepare_for_media_action(self) -> bool:
        """Verify the held row, then make one bounded rebind if it changed."""
        from mabowx.ui.chatbox import control_anchor_token

        target = self._target_identity()
        deadline = deadline_after(2.0)
        current_chat = str(getattr(self.parent, "who", "") or "").strip()
        if target.chat_name and current_chat != target.chat_name:
            raise MediaIdentityError("目标图片所属聊天已变化")
        self._prepared_media_point = None
        anchor = getattr(self, "media_row_anchor", None)
        if anchor is not None and not anchor.unique:
            raise MediaIdentityError("图片行锚点不唯一，拒绝点击", code="identity_ambiguous")

        def verify_held():
            if not media_candidate_in_target_chat(target, self):
                raise MediaIdentityError("图片所属聊天窗口代次已变化")
            token = control_anchor_token(self.control)
            if not media_row_matches(anchor, self.control, token):
                raise MediaIdentityError("图片行锚点或几何变化")
            if not control_fully_visible(self.control, getattr(self.parent, "message_list", None)):
                raise MediaIdentityError("图片行未完整位于消息视口")
            visual = verify_stable_candidate(target, self, timeout=min(1.2, max(0.0, deadline - time.monotonic())))
            if not media_row_matches(anchor, self.control, control_anchor_token(self.control)):
                raise MediaIdentityError("稳定性取样期间图片行发生变化")
            return visual

        try:
            if anchor is None or not self._activate_source_window():
                raise MediaIdentityError("持有图片行或所属窗口不可用")
            visual = verify_held()
        except EmergencyStopError:
            raise
        except Exception:
            require_media_budget(deadline)
            with ui_transaction(deadline=deadline):
                candidate = self._bind_fresh_candidate()
                if not self._activate_source_window():
                    raise MediaIdentityError("目标图片所属聊天窗口未能安全切到前台")
                message_list = getattr(self.parent, "message_list", None)
                token = getattr(candidate, "ui_anchor_token", None) or control_anchor_token(self.control)
                if not control_fully_visible(self.control, message_list):
                    raise MediaIdentityError("重新定位的图片行未完整位于消息视口", code="target_not_visible")
                rect = control_rect(self.control)
                hwnd = control_top_hwnd(self.control)
                if rect is None or not hwnd or hwnd != target.chat_hwnd:
                    raise MediaIdentityError("重绑后图片行窗口或矩形不可用")
                anchor = MediaRowAnchor(hwnd, token, rect, True, neighbors=media_row_neighbors(self.control))
                visual = verify_held()
                self.media_row_anchor = anchor

        require_media_budget(deadline)
        if visual.rect is None:
            raise MediaIdentityError("点击前没有取得缩略图的绝对矩形")
        row_rect = anchor.rect
        media_rect = tuple(int(value) for value in visual.rect)
        if not (
            row_rect[0] <= media_rect[0] < media_rect[2] <= row_rect[2]
            and row_rect[1] <= media_rect[1] < media_rect[3] <= row_rect[3]
        ):
            raise MediaIdentityError("缩略图矩形已离开目标消息行")
        self._prepared_media_point = (
            (media_rect[0] + media_rect[2]) // 2,
            (media_rect[1] + media_rect[3]) // 2,
        )
        self._prepared_media_row_rect = row_rect
        self._prepared_media_at = time.monotonic()
        return True

    def prepared_media_action_point(self) -> tuple[int, int]:
        """Consume the just-validated thumbnail point unless its row moved."""

        target = self._target_identity()
        point = getattr(self, "_prepared_media_point", None)
        expected_row = getattr(self, "_prepared_media_row_rect", None)
        prepared_at = float(getattr(self, "_prepared_media_at", 0.0) or 0.0)
        if (
            point is None
            or expected_row is None
            or time.monotonic() - prepared_at > PREPARED_MEDIA_CREDENTIAL_TTL_SEC
        ):
            raise MediaIdentityError("缩略图点击凭据不存在或已经过期")
        try:
            if not self.control.Exists(0):
                raise MediaIdentityError("缩略图控件在点击前已失效")
            row = self.control.BoundingRectangle
            current_row = (
                int(row.left),
                int(row.top),
                int(row.right),
                int(row.bottom),
            )
            top = self.control.GetTopLevelControl()
            current_hwnd = int(getattr(top, "NativeWindowHandle", 0) or 0)
        except MediaIdentityError:
            raise
        except Exception as exc:
            raise MediaIdentityError(f"点击前最终布局校验失败: {exc}") from exc
        if current_row != expected_row:
            delta = tuple(
                current - expected
                for current, expected in zip(current_row, expected_row)
            )
            raise MediaIdentityError(
                "缩略图消息行在校验后发生滚动或重排: "
                f"expected={expected_row} current={current_row} delta={delta}", code="target_moved"
            )
        if target.chat_hwnd and current_hwnd != target.chat_hwnd:
            raise MediaIdentityError("缩略图控件在点击前离开原聊天窗口")
        if target.window_runtime_id and not media_candidate_in_target_chat(target, self):
            raise MediaIdentityError("原聊天窗口代次在点击前已变化")
        from mabowx.ui.chatbox import control_anchor_token

        if not media_row_matches(self.media_row_anchor, self.control, control_anchor_token(self.control)):
            raise MediaIdentityError("点击前图片行锚点已变化", code="target_moved")
        if target.window_runtime_id and not control_fully_visible(
            self.control, getattr(self.parent, "message_list", None),
        ):
            raise MediaIdentityError("点击前图片行移出消息视口", code="target_moved")
        if target.chat_hwnd and get_foreground_window() != target.chat_hwnd:
            raise MediaIdentityError("原聊天窗口在点击前失去前台焦点")
        if not (
            current_row[0] <= point[0] < current_row[2]
            and current_row[1] <= point[1] < current_row[3]
        ):
            raise MediaIdentityError("缩略图点击点已离开目标消息行")
        return int(point[0]), int(point[1])

    def validate_dispatched_media_origin(self) -> bool:
        """Confirm the exact menu/preview still originates from the target row."""

        target = self._target_identity()
        point = getattr(self, "_prepared_media_point", None)
        expected_row = getattr(self, "_prepared_media_row_rect", None)
        if point is None or expected_row is None:
            raise MediaIdentityError("点击投递后缺少原消息几何凭据")
        try:
            if not self.control.Exists(0):
                raise MediaIdentityError("点击投递后原缩略图控件已失效")
            row = self.control.BoundingRectangle
            current_row = (
                int(row.left),
                int(row.top),
                int(row.right),
                int(row.bottom),
            )
        except MediaIdentityError:
            raise
        except Exception as exc:
            raise MediaIdentityError(f"点击投递后无法校验原消息矩形: {exc}") from exc
        if current_row != expected_row:
            delta = tuple(
                current - expected
                for current, expected in zip(current_row, expected_row)
            )
            raise MediaIdentityError(
                "点击投递后原消息行发生滚动或重排: "
                f"expected={expected_row} current={current_row} delta={delta}", code="target_moved"
            )
        from mabowx.ui.chatbox import control_anchor_token

        if not media_candidate_in_target_chat(target, self):
            raise MediaIdentityError("原聊天窗口代次在点击投递后已变化")
        if not media_row_matches(self.media_row_anchor, self.control, control_anchor_token(self.control)):
            raise MediaIdentityError("点击投递后原图片行锚点已变化", code="target_moved")
        if not control_fully_visible(self.control, getattr(self.parent, "message_list", None)):
            raise MediaIdentityError("点击投递后原图片行移出消息视口", code="target_moved")
        visual = verify_dispatched_candidate(target, self)
        if not media_row_matches(self.media_row_anchor, self.control, control_anchor_token(self.control)):
            raise MediaIdentityError("预览来源取样期间原图片行发生变化", code="target_moved")
        media_rect = visual.rect
        if media_rect is None or not (
            media_rect[0] <= int(point[0]) < media_rect[2]
            and media_rect[1] <= int(point[1]) < media_rect[3]
        ):
            raise MediaIdentityError("点击投递后原点击点不再属于目标缩略图")
        return True

    def click_prepared_media(self, point: tuple[int, int], *, right: bool) -> None:
        """Dispatch the validated click only to the captured chat HWND."""

        verified_point = self.prepared_media_action_point()
        normalized_point = int(point[0]), int(point[1])
        if normalized_point != verified_point:
            raise MediaIdentityError("缩略图点击点在投递前发生变化")
        target = self._target_identity()
        if not target.chat_hwnd:
            raise MediaIdentityError("缩略图目标缺少可定向投递的聊天 HWND")
        deadline = current_ui_deadline()
        if deadline is not None:
            require_media_budget(deadline)
        poster = post_right_click if right else post_left_click
        if not poster(target.chat_hwnd, verified_point[0], verified_point[1]):
            raise MediaIdentityError("无法把缩略图点击定向投递给原聊天窗口")

    def _verify_downloaded_path(self, path: str | Path) -> Path:
        target = self._target_identity()
        target_visual = target.visual
        self._last_media_candidate_path = str(path)
        try:
            result = compare_target_to_file(target, path)
        except Exception as exc:
            if isinstance(exc, OSError) and is_media_file_lock_error(exc):
                raise
            raise MediaIdentityError(f"下载图片无法完成身份校验: {exc}") from exc
        self._last_media_verification = {
            "matched": result.matched,
            "phash_distance": result.phash_distance,
            "color_distance": result.color_distance,
            "detail_distance": result.detail_distance,
            "variant": result.variant,
            "match_rule": result.match_rule,
            "match_profile": FILE_MATCH_PROFILE,
            "match_thresholds": FILE_MATCH_THRESHOLDS,
            "delivery_id": target.delivery_id,
            "raw_message_id": target.raw_message_id,
            "route": str(getattr(self, "_last_media_route", "") or ""),
            "target_width": getattr(target_visual, "width", None),
            "target_height": getattr(target_visual, "height", None),
            "target_aspect_ratio": getattr(target_visual, "aspect_ratio", None),
            "target_variance": getattr(target_visual, "variance", None),
            "target_rect": getattr(target_visual, "rect", None),
            "phash_threshold": FILE_VISUAL_MAX_DISTANCE,
            "color_threshold": FILE_COLOR_MAX_DISTANCE,
            "detail_threshold": FILE_DETAIL_MAX_DISTANCE,
            "variant_metrics": [
                {
                    "variant": name,
                    "phash_distance": phash_distance,
                    "color_distance": color_distance,
                    "detail_distance": detail_distance,
                }
                for name, phash_distance, color_distance, detail_distance
                in result.variant_metrics
            ],
        }
        if not result.matched:
            raise MediaFileMismatchError(
                "下载结果与接收时缩略图不一致，拒绝绑定: "
                f"phash_distance={result.phash_distance} "
                f"color_distance={result.color_distance} "
                f"detail_distance={result.detail_distance} variant={result.variant}"
            )
        return Path(path)

    def download(self, dir_path: str | Path | None = None, timeout: float = 30, *,
                 strict_clipboard: bool = False, guarded_clipboard_mode: str | None = None) -> Path:
        """Verify the downloaded image before publishing it to the destination."""
        deadline = deadline_after(timeout)
        if strict_clipboard:
            guarded_clipboard_mode = "strict"

        def finish(source):
            def verify(path):
                media_event("verify_downloaded_file")
                try:
                    self._verify_downloaded_path(path)
                finally:
                    self._last_media_candidate_path = str(source)

            path = _copy_media_file(source, dir_path, deadline=deadline, verify=verify)
            self._last_media_candidate_path = str(path)
            return path

        return _run_media_stages(
            self, lambda: self._download_unlocked(
                timeout=max(0.0, deadline - time.monotonic()), guarded_clipboard_mode=guarded_clipboard_mode,
            ),
            finish, deadline=deadline,
        )

    def _download_unlocked(
        self,
        dir_path: str | Path | None = None,
        timeout: float = 30,
        *,
        guarded_clipboard_mode: str | None = None,
    ) -> Path:
        self._last_media_candidate_path = ""
        self._last_media_verification = {}
        self._last_media_route = "preview"
        clipboard_options = {"guarded_clipboard_mode": guarded_clipboard_mode} if guarded_clipboard_mode is not None else {}
        return download_media_via_preview(self, dir_path=dir_path, timeout=timeout, **clipboard_options)


class EmotionMessage(HumanMessage):
    type = "emotion"
