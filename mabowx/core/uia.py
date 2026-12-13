"""UIA 基础能力。

Windows 专有；所有函数均为薄封装，方便后续加锁、重试和测试替身。
模块可以在非 Windows 平台导入，但调用函数会抛出明确的 RuntimeError。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from itertools import islice
from typing import Any

import sys as _sys

from .com import release_thread_locals_on_exit
from .locks import check_emergency_stop, current_ui_deadline, deadline_after, poll_wait

if _sys.platform == "win32":  # pragma: no cover - Windows 专属
    try:
        import uiautomation as auto
    except ImportError:
        # 目标机可能没有单独安装 uiautomation，回退到 mabowx 内嵌的
        # Apache-2.0 上游副本。
        from .._vendor import uiautomation as auto
else:  # pragma: no cover - Linux 纯逻辑测试环境
    auto = None  # type: ignore[assignment]



class ThreadLocalField:
    """Cache apartment-bound UIA data only on the thread that resolved it."""

    def __set_name__(self, owner, name):
        self.name = name

    def _fields(self, instance):
        storage = instance.__dict__.get("_uia_thread_fields")
        if storage is None:
            storage = instance.__dict__.setdefault("_uia_thread_fields", threading.local())
        if not storage.__dict__:
            release_thread_locals_on_exit(storage)
        return storage

    def __get__(self, instance, owner=None):
        if instance is None:
            return self
        return getattr(self._fields(instance), self.name, None)

    def __set__(self, instance, value):
        setattr(self._fields(instance), self.name, value)


def _require_uia() -> Any:
    if auto is None:
        raise RuntimeError("mabowx UIA 功能只能在 Windows 上使用")
    return auto


def find_main_window(
    name: str = "微信",
    class_name: str = "mmui::MainWindow",
    timeout: float = 5.0,
):
    """查找微信主窗口。"""
    auto_mod = _require_uia()
    # 优先按 Name + ClassName 查找。
    win = auto_mod.WindowControl(searchDepth=1, ClassName=class_name, Name=name)
    if win.Exists(timeout):
        return win
    # 英文/异常状态主窗口名称可能是 Weixin，按 ClassName 扫描顶层窗口。
    controls = find_top_level_controls(class_name=class_name, max_results=5)
    if controls:
        return controls[0]
    win = auto_mod.WindowControl(searchDepth=1, ClassName=class_name)
    if win.Exists(min(timeout, 3.0)):
        return win
    raise RuntimeError("未找到微信主窗口 mmui::MainWindow")


def find_top_level_control(
    class_name: str,
    name: str | None = None,
    timeout: float = 3.0,
):
    """按 ClassName 查找顶层 UIA 控件。"""
    auto_mod = _require_uia()
    kwargs: dict[str, Any] = {"searchDepth": 1, "ClassName": class_name}
    if name is not None:
        kwargs["Name"] = name
    control = auto_mod.Control(**kwargs)
    return control if control.Exists(timeout) else None


def control_from_handle(hwnd: int):
    """从 Win32 HWND 构造 UIA 控件。"""
    auto_mod = _require_uia()
    return auto_mod.ControlFromHandle(hwnd)


def control_from_point(x: int, y: int):
    return _require_uia().ControlFromPoint(x, y)


def click_screen(x: int, y: int, wait: float = 0.5) -> None:
    """在屏幕绝对坐标处单击。"""
    check_emergency_stop()
    auto_mod = _require_uia()
    auto_mod.Click(x, y, waitTime=wait)


def send_keys(keys: str, wait: float = 0.0) -> None:
    """向调用方已校验的当前前台窗口发送按键。"""
    check_emergency_stop()
    _require_uia().SendKeys(keys, waitTime=wait)


def right_click_screen(x: int, y: int, wait: float = 0.5) -> None:
    """在屏幕绝对坐标处右键单击。"""
    check_emergency_stop()
    auto_mod = _require_uia()
    auto_mod.RightClick(x, y, waitTime=wait)


def get_focused_control():
    """返回当前 UIA 焦点控件。"""
    return _require_uia().GetFocusedControl()


def activate(control, wait: float = 0.6) -> None:
    """把指定控件所属窗口切到前台。"""
    check_emergency_stop()
    control.SetActive(waitTime=wait)
    check_emergency_stop()
    control.SwitchToThisWindow(waitTime=wait)


def describe(control) -> dict[str, Any]:
    """读取控件常用 UIA 属性。"""
    return {
        "control_type": control.ControlTypeName,
        "name": control.Name,
        "class_name": control.ClassName,
        "automation_id": control.AutomationId,
        "rect": list(control.BoundingRectangle),
        "enabled": bool(control.IsEnabled),
        "hwnd": int(control.NativeWindowHandle or 0),
        "pid": int(control.ProcessId or 0),
    }


def dump_tree(control, max_nodes: int = 500) -> list[str]:
    """深度优先导出 UIA 子树，返回可读行。"""
    lines: list[str] = []
    stack: list[tuple[Any, int]] = [(control, 0)]
    seen = 0
    while stack and seen < max_nodes:
        current, depth = stack.pop()
        try:
            info = describe(current)
        except Exception:
            info = {"error": "<unreadable>"}
        lines.append(
            f"{'  ' * depth}{info.get('control_type', '?')} "
            f"Name={info.get('name', '')!r} Class={info.get('class_name', '')!r} "
            f"AutoId={info.get('automation_id', '')!r} Rect={info.get('rect')}"
        )
        seen += 1
        try:
            children = current.GetChildren()
        except Exception:
            children = []
        for child in reversed(children):
            stack.append((child, depth + 1))
    return lines


def _matches(control, control_type, name, class_name, automation_id):
    try:
        return ((automation_id is None or control.AutomationId == automation_id)
                and (class_name is None or control.ClassName == class_name)
                and (name is None or (control.Name in name if isinstance(name, tuple) else control.Name == name))
                and (not control_type or control.ControlTypeName == control_type))
    except Exception:
        return False


def find_native_descendant(root, *, class_name=None, automation_id=None):
    """Run one provider-side lookup instead of walking a large Qt tree via COM."""
    check_emergency_stop()
    if automation_id:
        prop, value = auto.PropertyId.AutomationIdProperty, automation_id
    elif class_name:
        prop, value = auto.PropertyId.ClassNameProperty, class_name
    else:
        raise ValueError("A UIA class name or automation ID is required")
    client = auto.uiautomation._AutomationClient.instance().IUIAutomation
    # TreeScope_Descendants = 4
    element = root.Element.FindFirst(4, client.CreatePropertyCondition(prop, value))
    return auto.Control.CreateControlFromElement(element) if element else None


def find_descendant(
    root,
    *,
    control_type: str | None = None,
    name: str | tuple[str, ...] | None = None,
    class_name: str | None = None,
    automation_id: str | None = None,
    timeout: float = 3.0,
    search_depth: int = 28,
    max_nodes: int = 1200,
    deadline: float | None = None,
    prune: Callable[[Any], bool] | None = None,
):
    """Find a bound control with bounded scans. A zero timeout makes one scan."""
    def matches(control):
        return _matches(control, control_type, name, class_name, automation_id)

    end = deadline_after(timeout if timeout > 0 else 0.15, deadline)
    while time.monotonic() < end:
        check_emergency_stop()
        control = find_shallow_descendant(
            root, matches, max_depth=search_depth, max_nodes=max_nodes,
            skip_document=False, deadline=end, prune=prune,
        )
        if control is not None or timeout <= 0:
            return control
        poll_wait(end)
    return None


def _children(control, max_nodes, deadline):
    try:
        # Walk siblings lazily in UIAutomation. GetChildren constructs the
        # entire sibling list before control returns to Python.
        first_child = getattr(control, "GetFirstChildControl", None)
        if first_child is None:
            yield from islice(control.GetChildren(), max_nodes)
            return
        child = first_child()
        while child is not None:
            yield child
            if deadline is not None and time.monotonic() >= deadline:
                return
            child = child.GetNextSiblingControl()
    except Exception:
        return


def iter_descendants(
    root, max_nodes: int = 5000, *, max_depth: int | None = None,
    skip_document: bool = False, deadline: float | None = None,
    prune: Callable[[Any], bool] | None = None,
):
    """深度优先遍历后代，直系子控件的深度为 1。"""
    if root is None or max_nodes <= 0 or (max_depth is not None and max_depth < 1):
        return
    if skip_document and getattr(root, "ControlTypeName", None) == "DocumentControl":
        return
    if deadline is None:
        deadline = current_ui_deadline()
    stack = [iter(_children(root, max_nodes, deadline))]
    seen = 0
    while stack and seen < max_nodes:
        if deadline is not None and time.monotonic() >= deadline:
            break
        current = next(stack[-1], None)
        if current is None:
            stack.pop()
            continue
        if deadline is not None and time.monotonic() >= deadline:
            break
        seen += 1
        if skip_document and getattr(current, "ControlTypeName", None) == "DocumentControl":
            continue
        yield current
        if (max_depth is None or len(stack) < max_depth) and not (prune and prune(current)):
            stack.append(iter(_children(current, max_nodes - seen, deadline)))


def find_shallow_descendant(
    root, matches: Callable[[Any], bool], *, max_depth: int,
    skip_document: bool = True, max_nodes: int = 256,
    deadline: float | None = None,
    prune: Callable[[Any], bool] | None = None,
):
    """单次浅层查找，返回遍历时取得的具体控件。"""
    for control in iter_descendants(
        root, max_nodes, max_depth=max_depth, skip_document=skip_document,
        deadline=deadline, prune=prune,
    ):
        if matches(control) and (deadline is None or time.monotonic() < deadline):
            return control
    return None


def find_controls(
    root,
    *,
    control_type: str | None = None,
    name: str | None = None,
    class_name: str | None = None,
    automation_id: str | None = None,
    max_results: int = 50,
    max_nodes: int = 1200,
    search_depth: int = 28,
    deadline: float | None = None,
    prune: Callable[[Any], bool] | None = None,
) -> list:
    """查找所有满足条件的后代控件。"""
    result: list[Any] = []
    if deadline is None:
        deadline = current_ui_deadline()
    if max_results <= 0:
        return result
    for current in iter_descendants(root, max_nodes=max_nodes, max_depth=search_depth,
                                    deadline=deadline, prune=prune):
        if _matches(current, control_type, name, class_name, automation_id):
            if deadline is not None and time.monotonic() >= deadline:
                break
            result.append(current)
            if len(result) >= max_results:
                break
    return result


def control_is_live(control) -> bool:
    """Validate a bound element with a direct property read."""
    try:
        if control is None:
            return False
        return bool(control.ControlTypeName)
    except AttributeError:
        # Lightweight adapters may only provide Exists().
        exists = getattr(control, "Exists", None)
        try:
            return exists is None or bool(exists(0))
        except Exception:
            return False
    except Exception:
        return False


def find_top_level_controls(
    class_name: str,
    name: str | None = None,
    pid: int | None = None,
    max_results: int = 50,
    diagnostics: dict | None = None,
    deadline: float | None = None,
    max_nodes: int = 512,
) -> list:
    """查找顶层控件；可选 diagnostics 保留原本被跳过的 UIA 错误。"""
    if deadline is None:
        deadline = current_ui_deadline()
    if max_results <= 0 or max_nodes <= 0 or (deadline is not None and time.monotonic() >= deadline):
        return []
    auto_mod = _require_uia()
    root = auto_mod.GetRootControl()
    result: list[Any] = []
    if diagnostics is not None:
        diagnostics.update(property_errors=0, pid_mismatches=0, enumeration_error=False, last_error=None)
    try:
        children = root.GetChildren() if diagnostics is not None else _children(root, max_nodes, deadline)
    except Exception as exc:
        if diagnostics is not None:
            diagnostics.update(enumeration_error=True, last_error=f"{type(exc).__name__}: {exc}"[:240])
        return result
    for current in islice(children, max_nodes):
        if deadline is not None and time.monotonic() >= deadline:
            break
        try:
            if class_name and current.ClassName != class_name:
                continue
            if name is not None and current.Name != name:
                continue
            if pid is not None and int(current.ProcessId or 0) != pid:
                if diagnostics is not None:
                    diagnostics["pid_mismatches"] += 1
                continue
        except Exception as exc:
            if diagnostics is not None:
                diagnostics["property_errors"] += 1
                diagnostics["last_error"] = f"{type(exc).__name__}: {exc}"[:240]
            continue
        result.append(current)
        if len(result) >= max_results:
            break
    return result
