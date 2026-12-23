"""Identify senders using row visuals and the group avatar menu."""

from __future__ import annotations

import time

from mabowx.core import uia
from mabowx.core.locks import check_emergency_stop, EmergencyStopError, uilock
from mabowx.core.win32 import (
    capture_window_rect,
    enum_windows_by_pid,
    get_foreground_window,
    get_window_owner,
    post_middle_click,
    post_right_click,
)
from mabowx.logger import wxlog
from mabowx.msgs import parse_content
from mabowx.msgs.identity import (
    MEDIA_ROW_CLIPPED, MediaIdentityError, capture_media_control_visual, control_fully_visible, control_top_hwnd,
)
from mabowx.msgs.msg import _classify_message
from mabowx.param import WxParam
from mabowx.utils.tools import detect_message_direction

from ..avatar_cache import avatar_evidence, group_label_stamp
from ..component import close_overlay
from . import controls
from .anchors import control_anchor_token
from .avatar_capture import _get_avatar_capture_hooks, GROUP_SENDER_HEAD_CLASS
from .controls import _control_dpi_scale, is_chatroom_control, iter_chat_title_labels, _rect_tuple


GROUP_SENDER_FOCUS_TIMEOUT_SEC = 0.22
AVATAR_MENU_NATIVE_CLASSES = frozenset(
    {"mmui::XMenu", "Qt51514QWindowToolSaveBits", "CMenuWnd"}
)


def group_sender_head_point(control, direction: str | None, *, root_hwnd: int = 0) -> tuple[int, int] | None:
    """返回头像探测点（屏幕绝对坐标）。"""
    if direction not in {"friend", "self"}:
        return None
    try:
        rect = control.BoundingRectangle
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
    except Exception:
        return None
    scale = _control_dpi_scale(control, root_hwnd)
    if width < int(110 * scale) or height < int(35 * scale):
        return None
    # 头像命中点使用消息行左/右上角固定 (51, 30) 偏移。仅在异常窄行
    # 中向内收缩，正常微信消息行保持同一命中位置。
    horizontal = min(round(WxParam.DEFAULT_MESSAGE_XBIAS * scale), max(int(20 * scale), width // 8))
    vertical = min(round(WxParam.DEFAULT_MESSAGE_YBIAS * scale), height - 2)
    x = int(rect.left) + horizontal
    if direction == "self":
        x = int(rect.right) - horizontal
    return x, int(rect.top) + vertical


def group_sender_from_focused_control(
    message_control,
    focused_control,
    direction: str | None,
) -> str:
    """校验隐藏头像焦点控件并返回群成员显示名。

    微信 4.1.x 的消息 ``ListItem`` 没有 UIA 子节点；在头像处右键后，
    ``GetFocusedControl`` 会临时返回 ``ContactHeadView``，其 ``Name``
    就是群里显示的发送者。这里同时校验类名、顶层 HWND、矩形包含关系
    和左右方向，避免把其他窗口或消息菜单的焦点误认成发送者。
    """
    matched, name = message_avatar_from_focused_control(
        message_control,
        focused_control,
        direction,
    )
    return name if matched and name else ""


def message_avatar_from_focused_control(
    message_control,
    focused_control,
    direction: str | None,
) -> tuple[bool, str]:
    """校验一次头像焦点命中，并返回 ``(命中, 显示名)``。

    方向识别只需要确认真实的 ``ContactHeadView`` 位于消息对应一侧；
    群发送者解析则额外使用其 ``Name``。自己的头像在少数微信状态下可能
    暂时没有 Name，因此 Name 为空不能否定一个几何和窗口身份都有效的
    方向命中。
    """
    if message_control is None or focused_control is None:
        return False, ""
    if direction not in {"friend", "self"}:
        return False, ""
    try:
        if str(getattr(focused_control, "ClassName", "") or "") != GROUP_SENDER_HEAD_CLASS:
            return False, ""
        if str(getattr(focused_control, "ControlTypeName", "") or "") != "ButtonControl":
            return False, ""
        name = str(getattr(focused_control, "Name", "") or "").strip()

        message_rect = message_control.BoundingRectangle
        head_rect = focused_control.BoundingRectangle
        message_left = int(message_rect.left)
        message_top = int(message_rect.top)
        message_right = int(message_rect.right)
        message_bottom = int(message_rect.bottom)
        head_left = int(head_rect.left)
        head_top = int(head_rect.top)
        head_right = int(head_rect.right)
        head_bottom = int(head_rect.bottom)
        if head_right <= head_left or head_bottom <= head_top:
            return False, ""
        try:
            message_hwnd = int(message_control.GetTopLevelControl().NativeWindowHandle or 0)
        except Exception:
            message_hwnd = 0
        scale = controls.get_window_dpi_scale(message_hwnd)
        margin = round(4 * scale)
        if (
            head_left < message_left - margin
            or head_right > message_right + margin
            or head_top < message_top - margin
            or head_bottom > message_bottom + margin
        ):
            return False, ""
        width = message_right - message_left
        head_center = (head_left + head_right) / 2
        side_limit = min(round(240 * scale), max(round(110 * scale), int(width * 0.28)))
        if direction == "friend" and head_center > message_left + side_limit:
            return False, ""
        if direction == "self" and head_center < message_right - side_limit:
            return False, ""

        try:
            head_top_control = focused_control.GetTopLevelControl()
            head_hwnd = int(getattr(head_top_control, "NativeWindowHandle", 0) or 0)
            if message_hwnd and head_hwnd and message_hwnd != head_hwnd:
                return False, ""
        except Exception:
            # 某些测试替身和旧 UIA Provider 没有顶层句柄；矩形/类名校验
            # 仍足以使用，真机对象则会走上面的严格分支。
            pass
        return True, name
    except Exception:
        return False, ""


class _BatchMessageFrame:
    """Lazily capture a viewport and share its crops within one page read."""

    def __init__(self, box, rows):
        self.box = box
        self.rows = tuple(rows)
        self.attempted = False
        self.positions = {}
        self.images = {}
        self.state = None

    def _state(self):
        edges = self.rows[:1] + self.rows[-1:]
        try:
            foreground = get_foreground_window()
        except Exception:
            foreground = None
        return (
            getattr(self.box.root, "HWND", None),
            foreground,
            (getattr(self.box, "_viewport_generation", 0), id(getattr(self.box, "_message_list", None))),
            _rect_tuple(getattr(self.box, "_message_list", None)),
            tuple((control_anchor_token(row), _rect_tuple(row)) for row in edges),
        )

    def row(self, control, token, *, sample=0):
        state = self._state()
        hwnd, _, _, bounds, _ = state
        rect = _rect_tuple(control)
        if not hwnd or not bounds or not rect or control_anchor_token(control) != token:
            return None
        if control_top_hwnd(control) not in (0, hwnd):
            return None
        position = rect, token
        if state != self.state or self.positions.get(id(control)) != position:
            self.state = state
            self.images.clear()
            self.positions = {id(row): (_rect_tuple(row), control_anchor_token(row)) for row in self.rows}
        if self.positions.get(id(control)) != position:
            return None
        left, top, right, bottom = rect
        x, y, limit_x, limit_y = bounds
        if not (x <= left < right <= limit_x and y <= top < bottom <= limit_y):
            return None
        self.attempted = True
        if len(self.rows) == 1:
            bounds = rect
            x, y = left, top
        if sample not in self.images:
            self.images[sample] = None
            try:
                image = capture_window_rect(hwnd, bounds, require_print=True)
            except EmergencyStopError:
                raise
            except Exception:
                return None
            if self._state() != state or _rect_tuple(control) != rect or control_anchor_token(control) != token:
                self.images.clear()
                return None
            self.images[sample] = image
        image = self.images[sample]
        if image is None:
            return None
        return image.crop((left - x, top - y, right - x, bottom - y))

    def media_visual(self, control, direction):
        image = self.row(control, control_anchor_token(control))
        if image is None:
            return capture_media_control_visual(control, direction)
        return capture_media_control_visual(control, direction, image=image)

    def media_sampler(self, token):
        sample = 0

        def capture(control, direction):
            nonlocal sample
            # The first two samples can be shared across rows, but the two
            # rounds use independent PrintWindow calls.
            image = self.row(control, token, sample=sample) if sample < 2 else None
            sample += 1
            if image is None:
                if (control_anchor_token(control) != token or control_top_hwnd(control) != self.box.root.HWND
                        or not control_fully_visible(control, self.box.message_list)):
                    raise MediaIdentityError("接收时图片行已移出视口或被复用", code=MEDIA_ROW_CLIPPED)
                return capture_media_control_visual(control, direction)
            return capture_media_control_visual(control, direction, image=image)

        return capture


# Kept for the existing avatar probe tests and private callers.
_BatchAvatarFrame = _BatchMessageFrame


class _SenderProbeMixin:
    def is_group_chat(self) -> bool:
        """通过窗口标识或标题栏成员数判断当前是否为群聊。"""
        root_control = getattr(self.root, "control", None)
        if root_control is None:
            return False
        is_chatroom = is_chatroom_control(root_control)
        chat_name = (
            getattr(self.root, "who", None) if is_chatroom else self.who
        ) or getattr(self, "_cache_chat_name", None)
        key = (chat_name, getattr(self.root, "HWND", None))
        if is_chatroom:
            self._group_chat_cache = (key, root_control, True)
            return True
        cached = getattr(self, "_group_chat_cache", None)
        if cached is not None and cached[0] == key and cached[1] is root_control:
            return cached[2]
        found_name = found_count = False
        for label, _ in iter_chat_title_labels(root_control):
            if label.endswith("current_chat_count_label"):
                found_count = True
                break
            found_name = True
        if found_count or found_name:
            self._group_chat_cache = (key, root_control, found_count)
        return found_count

    @uilock
    def _probe_avatar_side(
        self,
        control,
        direction: str,
        *,
        focus_timeout: float = GROUP_SENDER_FOCUS_TIMEOUT_SEC,
    ) -> tuple[bool, str]:
        """在消息指定一侧命中真实头像控件；始终收尾本次弹出菜单。"""
        if direction not in {"friend", "self"}:
            return False, ""
        try:
            if not control.Exists(0):
                return False, ""
            root_hwnd = int(
                getattr(self.root, "HWND", 0)
                or getattr(getattr(self.root, "control", None), "NativeWindowHandle", 0)
                or 0
            )
            if not root_hwnd:
                return False, ""
            message_top = control.GetTopLevelControl()
            message_hwnd = int(getattr(message_top, "NativeWindowHandle", 0) or 0)
            if message_hwnd and message_hwnd != root_hwnd:
                return False, ""
            point = group_sender_head_point(control, direction, root_hwnd=root_hwnd)
            if point is None:
                return False, ""
            viewport = _rect_tuple(getattr(self, "_message_list", None))
            if viewport and not (viewport[0] <= point[0] < viewport[2]
                                 and viewport[1] <= point[1] < viewport[3]):
                return False, ""
        except Exception:
            return False, ""

        # Do not overwrite a menu the user already has open in this chat.  A
        # probe-created popup is selected below by exact PID + owner + UIA class
        # and by being absent from this pre-click visible set.
        root_pid = int(getattr(self.root, "pid", 0) or 0)
        baseline_menu_hwnds: set[int] = set()
        if root_pid:
            try:
                for window in enum_windows_by_pid(root_pid):
                    if (
                        not window.visible
                        or window.class_name not in AVATAR_MENU_NATIVE_CLASSES
                        or get_window_owner(window.hwnd) != root_hwnd
                    ):
                        continue
                    candidate = uia.control_from_handle(window.hwnd)
                    if str(getattr(candidate, "ClassName", "") or "") == "mmui::XMenu":
                        baseline_menu_hwnds.add(int(window.hwnd))
            except Exception:
                baseline_menu_hwnds = set()
        if baseline_menu_hwnds:
            wxlog.debug(
                "头像方向探测跳过: "
                f"chat={self.who!r} existing_menu={sorted(baseline_menu_hwnds)!r}"
            )
            return False, ""

        posted = False
        matched = False
        sender = ""
        matched_control = None
        head_rect_t0 = None
        msg_rect_t0 = None
        anchor_t0 = ""
        try:
            check_emergency_stop()
            control.SetFocus()
            metrics = getattr(getattr(self, "_poll_context", None), "metrics", None)
            if metrics is not None:
                metrics["right_click_probes"] += 1
            posted = post_right_click(root_hwnd, point[0], point[1])
            if not posted:
                return False, ""
            # Read the avatar focus after right-click + middle-click.
            if not post_middle_click(root_hwnd, point[0], point[1]):
                return False, ""
            deadline = time.monotonic() + max(0.02, float(focus_timeout))
            while True:
                check_emergency_stop()
                focused = uia.get_focused_control()
                matched, sender = message_avatar_from_focused_control(
                    control,
                    focused,
                    direction,
                )
                if matched:
                    matched_control = focused
                    head_rect_t0 = _rect_tuple(focused)
                    msg_rect_t0 = _rect_tuple(control)
                    anchor_t0 = control_anchor_token(control)
                    return True, sender
                if time.monotonic() >= deadline:
                    return False, ""
                time.sleep(0.02)
        except Exception as exc:
            wxlog.debug(
                f"头像方向探测失败: chat={self.who!r} "
                f"direction={direction} error={exc}"
            )
            return False, ""
        finally:
            if posted:
                try:
                    from mabowx.ui.component import Menu

                    # Synchronous clicks have already returned. Only inspect
                    # a popup that still exists; do not wait for a dismissed one.
                    pending = [window for window in enum_windows_by_pid(root_pid)
                               if window.visible and window.hwnd not in baseline_menu_hwnds
                               and window.class_name in AVATAR_MENU_NATIVE_CLASSES
                               and get_window_owner(window.hwnd) == root_hwnd]
                    if pending:
                        close_overlay(Menu(
                            self.root, timeout=0.0 if matched else 0.25,
                            anchor=None, baseline_hwnds=baseline_menu_hwnds,
                            require_new=True, expected_owner_hwnd=root_hwnd,
                        ))
                except Exception as exc:
                    wxlog.debug(f"头像菜单清理失败: {exc}")
            if matched and matched_control is not None:
                try:
                    hooks = _get_avatar_capture_hooks()
                    if callable(hooks[0]) and callable(hooks[1]):
                        snapshot = dict(direction=direction, head_rect_t0=head_rect_t0,
                                        msg_rect_t0=msg_rect_t0, anchor_t0=anchor_t0)
                        if hooks[3]:
                            self._queue_avatar_capture(root_hwnd, root_pid, sender, hooks, snapshot)
                        else:
                            self._maybe_capture_probed_avatar(matched_control, control, sender,
                                                              root_hwnd, hooks=hooks, **snapshot)
                except Exception as exc:
                    wxlog.debug(f"头像旁路采集异常: chat={self.who!r} sender={sender!r} error={exc}")

    def _detect_avatar_direction(self, control, *, anchor_token=None) -> tuple[str, str] | None:
        """最近发送过的正文优先探测右侧，其余消息优先探测左侧。"""
        if anchor_token is None:
            anchor_token = control_anchor_token(control)
        class_name, _, raw_name = anchor_token[1].partition("\x1f")
        sent_at = getattr(self, "_sent_texts", {}).get(raw_name)
        sides = ("self", "friend") if sent_at is not None and time.time() - sent_at < 300 else ("friend", "self")
        started = time.monotonic()
        viewport = _rect_tuple(getattr(self, "_message_list", None))
        if viewport:
            row = _rect_tuple(control)
            if row and (row[1] < viewport[1] or row[3] > viewport[3]):
                # Both sides share the same Y. A clipped row can still have a
                # visible avatar, so skip only if the actual probe is outside.
                point = group_sender_head_point(control, "friend", root_hwnd=getattr(self.root, "HWND", 0))
                if point and not viewport[1] <= point[1] < viewport[3]:
                    wxlog.debug(f"头像探测点不在视口: row={row} viewport={viewport}")
                    return None
        for attempt in range(3):
            check_emergency_stop()
            for direction in sides:
                matched, sender = self._probe_avatar_side(control, direction)
                if matched:
                    wxlog.debug(
                        "头像方向探测命中: "
                        f"chat={getattr(self, '_cache_chat_name', '')!r} direction={direction} sender={sender!r} "
                        f"anchor={anchor_token!r} "
                        f"attempt={attempt + 1} "
                        f"elapsed_ms={(time.monotonic() - started) * 1000:.1f}"
                    )
                    return direction, sender
        wxlog.debug(
            "头像方向探测未命中: "
            f"class={class_name!r} row={_rect_tuple(control)} "
            f"viewport={viewport} "
            f"chat={getattr(self, '_cache_chat_name', '')!r} elapsed_ms={(time.monotonic() - started) * 1000:.1f}"
        )
        return None

    def _identity_for(
        self, control, *, probe_avatar: bool = True, anchor_token=None, frame=None,
    ) -> tuple[str | None, str, str]:
        """每次读取当前头像；方向、发送者和来源仅属于本次消息对象。"""
        if anchor_token is None:
            anchor_token = control_anchor_token(control)
        class_name, _, raw_name = anchor_token[1].partition("\x1f")
        if class_name in ("mmui::ChatItemView", "mmui::ChatSystemInfoItemView", "mmui::ChatAppReaderItemView"):
            return None, "", "system"
        hwnd = getattr(self.root, "HWND", None)
        image = evidence = label = None
        if frame is not None and hwnd:
            try:
                image = frame.row(control, anchor_token)
                if image is not None:
                    scale = controls.get_window_dpi_scale(hwnd)
                    x = min(round(WxParam.DEFAULT_MESSAGE_XBIAS * scale), image.width // 8)
                    y = round(WxParam.DEFAULT_MESSAGE_YBIAS * scale)
                    evidence = avatar_evidence(image, ((x, y), (image.width-x, y)), max(6, round(10*scale)))
            except Exception:
                pass
        try:
            sent_text_match = False
            if evidence and probe_avatar:
                side, pixels = evidence
                group = self.is_group_chat()
                if side == "self" and group:
                    return side, "", "visual_confirmed"
                if not group and side == "friend":
                    self._prune_sent_marks()
                    sent_text_match = raw_name in self._sent_texts
                    if not sent_text_match and self._sent_texts:
                        classification = _classify_message(control, class_name=class_name, raw_name=raw_name)
                        msg_type = classification.message_class.type
                        body = (classification.parsed[0] if msg_type == "quote" and classification.parsed
                                else parse_content(msg_type, raw_name))
                        sent_text_match = body in self._sent_texts
                if not group and not sent_text_match:
                    # A host can explicitly request the verified, full-size avatar.
                    # Preserve that opt-in capture even when direction needs no probe.
                    want, deliver, _, _ = _get_avatar_capture_hooks()
                    name = self.who if side == "friend" else getattr(self.root, "nickname", "") or "__SELF__"
                    try:
                        if callable(want) and callable(deliver) and want(self.who, name, is_bot=side == "self"):
                            self._probe_avatar_side(control, side)
                    except EmergencyStopError:
                        raise
                    except Exception as exc:
                        wxlog.debug(f"头像采集回调失败: {exc}")
                    return side, "", "visual_confirmed"
                if group and side == "friend":
                    label = group_label_stamp(image, x, scale)
                    if label:
                        sender = self._avatar_cache.lookup(self.who, side, pixels, label)
                        if sender:
                            return side, sender, "avatar_cache"
            if probe_avatar:
                result = self._detect_avatar_direction(control, anchor_token=anchor_token)
                if result is not None:
                    if (label and result[0] == evidence[0] and result[1]
                            and control_anchor_token(control) == anchor_token
                            and (_rect_tuple(control), anchor_token) == frame.positions.get(id(control))):
                        self._avatar_cache.remember(self.who, result[0], evidence[1], result[1], label)
                    return result[0], result[1], "avatar"
            if sent_text_match:
                return "self", "", "fallback"
            if frame is not None and frame.attempted:
                direction = detect_message_direction(control, hwnd=hwnd, image=image) if image is not None else None
            else:
                direction = detect_message_direction(control, hwnd=hwnd)
            return direction, "", "visual" if direction else "fallback"
        except EmergencyStopError:
            raise
        except Exception:
            return None, "", "fallback"

    def _direction_for_message(self, msg_type: str, raw_name: str, content: str) -> str | None:
        """确定性方向判断：不依赖截图。

        规则：
        - 系统/时间/公众号消息返回 None，由类型层标记为 system；
        - mabowx 自己发送过的文本/文件名 -> self；
        - 文件进度消息 -> self；
        - 其余真人消息 -> friend。

        局限：用户在微信界面手动发送、且未经过 mabowx 的自发消息会按
        friend 处理；bot 正常收发流程不受影响。
        """
        self._prune_sent_marks()
        if msg_type in ("system", "official", "time"):
            return None
        if msg_type == "file" and content.startswith("进度"):
            return "self"
        if msg_type in ("text", "quote", "other") and raw_name in self._sent_texts:
            return "self"
        if content in self._sent_texts:
            return "self"
        if msg_type == "file" and content in self._sent_filenames:
            return "self"
        return "friend"

    def _sender_for(self, direction: str | None, msg_type: str) -> str:
        if direction == "self":
            return getattr(self.root, "nickname", None) or "我"
        if direction == "friend":
            if self.is_group_chat():
                # 群成员名需要在消息差分完成后，通过隐藏头像焦点控件补齐。
                # 此处保持空值，避免 sender 的延迟变化干扰尾锚点/重复检测。
                return ""
            return self.who
        if msg_type == "system":
            return "系统"
        if msg_type == "official":
            return "公众号"
        return ""

    def _extract_group_sender(self, message) -> str:
        """对单条群消息执行一次头像焦点探测。"""
        control = getattr(message, "control", None)
        direction = str(getattr(message, "direction", "") or "")
        if direction != "friend" or control is None:
            return ""
        # 方向探测已确定为左侧后，这里只需在同一侧补取可能暂时为空的 Name。
        for _attempt in range(2):
            check_emergency_stop()
            matched, sender = self._probe_avatar_side(control, "friend")
            if matched:
                if sender:
                    return sender
            time.sleep(0.04)
        return ""

    def _resolve_group_senders(self, messages: list) -> list:
        """只为即将交付的群聊来信补齐 sender，不污染消息差分基线。"""
        candidates = [
            message
            for message in messages
            if str(getattr(message, "direction", "") or "") == "friend"
            and not str(getattr(message, "sender", "") or "").strip()
            and str(getattr(message, "type", "") or "")
            not in {"system", "time", "official"}
        ]
        if not candidates:
            return messages

        if not self.is_group_chat():
            return messages
        resolved = 0
        for message in candidates:
            started = time.monotonic()
            sender = self._extract_group_sender(message)
            metrics = getattr(getattr(self, "_poll_context", None), "metrics", None)
            if metrics is not None:
                metrics["identity_probe_ms"] += (time.monotonic() - started) * 1000
            if sender:
                message.sender = sender
                resolved += 1
            else:
                wxlog.debug(
                    "群聊发送者未识别: "
                    f"chat={self.who!r} type={getattr(message, 'type', '')!r} "
                    f"content={str(getattr(message, 'content', '') or '')[:80]!r}"
                )
        if resolved:
            wxlog.debug(
                f"群聊发送者已识别: chat={self.who!r} "
                f"resolved={resolved}/{len(candidates)}"
            )
        return messages
