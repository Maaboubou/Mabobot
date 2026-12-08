"""Insert and verify WeChat mention objects in the draft."""

from __future__ import annotations

import time

from mabowx.core import uia
from mabowx.core.clipboard import set_text
from mabowx.core.locks import check_emergency_stop, deadline_after, poll_wait, uilock
from mabowx.core.selectors import runtime_selector
from mabowx.logger import wxlog
from mabowx.param import WxResponse


MENTION_OBJECT_CHARACTER = "\ufffc"


class _MentionMixin:
    @uilock
    def input_at(
        self,
        members: str | list[str],
        *,
        exact: bool = True,
        verify: bool = True,
    ) -> WxResponse:
        """在输入框中 @ 一个或多个群成员，并验证富文本对象。"""
        if isinstance(members, str):
            members = [members]
        normalized = []
        for member in members:
            value = str(member or "").strip().lstrip("@").strip()
            if value and value not in normalized:
                normalized.append(value)
        if not normalized:
            return WxResponse.failure("@成员不能为空")
        baseline = self.get_edit_text().count(MENTION_OBJECT_CHARACTER) if verify else 0
        for expected_count, member in enumerate(normalized, start=baseline + 1):
            if not self._activate_editbox():
                return WxResponse.failure("输入框不存在")
            check_emergency_stop()
            self.input_control.SendKeys("@", waitTime=0.03)
            if self._wait_mention_popup(timeout=0.8) is None:
                return WxResponse.failure("未出现群成员 @ 列表，请确认当前聊天是群聊")
            # 输入搜索词，让微信检索整个群；粘贴避免昵称被解释为快捷键。
            set_text(member)
            check_emergency_stop()
            self.input_control.SendKeys("{Ctrl}v", waitTime=0.06)
            matches = self._find_mention_items(member, timeout=3.0, exact=exact)
            if not matches:
                # 没有弹窗时 Esc 会把微信主窗口隐藏到托盘。
                popup = uia.find_descendant(
                    self.root.control, class_name="mmui::ChatMentionList", timeout=0,
                )
                if popup is not None:
                    check_emergency_stop()
                    self.input_control.SendKeys("{Esc}", waitTime=0.03)
                return WxResponse.failure(f"未找到@成员：{member}")
            if exact and len(matches) != 1:
                check_emergency_stop()
                self.input_control.SendKeys("{Esc}", waitTime=0.2)
                return WxResponse.failure(f"@成员精确匹配不唯一：{member}")
            check_emergency_stop()
            matches[0].Click(simulateMove=False, waitTime=0.03)
            if verify:
                deadline = deadline_after(0.8)
                object_count = self.get_edit_text().count(MENTION_OBJECT_CHARACTER)
                while object_count != expected_count and time.monotonic() < deadline:
                    check_emergency_stop()
                    poll_wait(deadline, 0.02)
                    object_count = self.get_edit_text().count(MENTION_OBJECT_CHARACTER)
                if object_count != expected_count:
                    return WxResponse.failure(
                        f"@成员富文本校验失败：{member} "
                        f"expected={expected_count} actual={object_count}"
                    )
        return WxResponse.success(
            data={
                "mentioned_users": normalized,
                "verified_mention_objects": len(normalized) if verify else None,
            }
        )

    def _wait_mention_popup(self, timeout: float = 0.8):
        deadline = deadline_after(timeout)
        while True:
            check_emergency_stop()
            popup = uia.find_descendant(
                self.root.control, class_name="mmui::ChatMentionList", timeout=0,
            )
            if popup is not None or time.monotonic() >= deadline:
                return popup
            poll_wait(deadline, 0.02)

    def _find_mention_items(
        self,
        member: str,
        timeout: float = 3.0,
        *,
        exact: bool = True,
    ) -> list:
        started = time.monotonic()
        deadline = deadline_after(timeout)
        previous = None
        stable_since = started
        while True:
            check_emergency_stop()
            # UIA 原生查询到弹窗即停止，不遍历整棵聊天消息树。
            popup = uia.find_descendant(
                self.root.control, class_name="mmui::ChatMentionList", timeout=0,
            )
            candidates, matches, names = [], [], []
            if popup is not None:
                for candidate in uia.iter_descendants(popup, max_nodes=500):
                    try:
                        if candidate.ControlTypeName != "ListItemControl":
                            continue
                        name = str(candidate.Name or "")
                        first = name.splitlines()[0].strip() if name else ""
                        candidates.append(candidate)
                        names.append(first)
                        matched = first == member if exact else member in first
                        if matched:
                            matches.append(candidate)
                    except Exception:
                        continue
            now = time.monotonic()
            signature = tuple(names)
            if signature != previous:
                previous, stable_since = signature, now
            # 等待搜索列表稳定，避免刚输入搜索词时把未过滤列表当作结果。
            settled = now - stable_since >= 0.06
            if matches and (settled or timeout <= 0):
                return matches
            # 微信仅暴露联系人备注，但搜索同时覆盖群昵称。例如搜索
            # “关家辉Gerry”时唯一候选 Name 为“Gerry”。与原库一致，接受
            # 已稳定的唯一搜索结果；不把多个模糊候选中的第一个当作目标。
            if (not matches and len(candidates) == 1 and settled
                    and now - started >= 0.15
                    and self.get_edit_text().endswith("@" + member)):
                return candidates
            if now >= deadline:
                return []
            poll_wait(deadline, 0.02)
