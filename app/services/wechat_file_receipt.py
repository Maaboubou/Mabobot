"""A submitted bubble ends the send operation without claiming upload completion."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
import ntpath
import os
from pathlib import Path


def _path_key(path):
    path = str(path)
    if ntpath.splitdrive(path)[0] or "\\" in path:
        return ntpath.normcase(ntpath.normpath(path))
    return os.path.normpath(path)


@dataclass(frozen=True)
class FileSendResult:
    state: str
    error_code: str | None = None
    confirmed_items: tuple[str, ...] = ()
    message: str = ""
    request_id: str = ""
    replayed: bool = False
    submitted_items: tuple[str, ...] = ()

    @property
    def accepted_items(self) -> tuple[str, ...]:
        return self.confirmed_items + self.submitted_items

    @property
    def ok(self) -> bool:
        return self.state in {"confirmed", "submitted"}

    @property
    def send_unconfirmed(self) -> bool:
        return self.state in {"uncertain", "partial"}

    def __bool__(self) -> bool:
        return self.ok

    def as_dict(self):
        result = {"state": self.state, "error_code": self.error_code, "send_unconfirmed": self.send_unconfirmed,
                  "confirmed_items": list(self.confirmed_items), "message": self.message, "request_id": self.request_id}
        if self.replayed:
            result["replayed"] = True
        if self.submitted_items:
            result["submitted_items"] = list(self.submitted_items)
        return result

    @classmethod
    def from_receipt(cls, response, requested, *, request_id=""):
        if isinstance(response, cls):
            return response
        result = cls._parse(response, requested, request_id)
        return replace(result, replayed=True) if isinstance(response, dict) and response.get("replayed") is True else result

    @classmethod
    def _parse(cls, response, requested, request_id):
        if not isinstance(response, dict):
            return cls("uncertain", "send_unconfirmed", message="缺少微信文件确认回执", request_id=request_id)
        details = response.get("data")
        if not isinstance(details, dict):
            details = response
        state, code = details.get("state"), details.get("error_code")
        state = state if isinstance(state, str) else None
        code = code if isinstance(code, str) else None
        message = str(response.get("message") or "")
        reported_id = details.get("request_id") or response.get("request_id")
        if isinstance(reported_id, str) and reported_id:
            if request_id and reported_id != request_id:
                return cls("uncertain", "send_unconfirmed", message="微信文件回执请求 ID 不匹配", request_id=request_id)
            request_id = reported_id

        if state in {"confirmed", "submitted", "partial"}:
            def counts(field):
                items = details.get(field, [])
                if not isinstance(items, list) or not all(isinstance(path, str) for path in items):
                    raise ValueError("invalid receipt item")
                return Counter(map(_path_key, items))

            try:
                completed, pending = counts("confirmed_items"), counts("submitted_items")
            except ValueError:
                return cls("uncertain", "send_unconfirmed", message=message, request_id=request_id)
            confirmed, submitted = [], []
            requested = (str(requested),) if isinstance(requested, (str, Path)) else tuple(map(str, requested))
            for path in requested:
                key = _path_key(path)
                if completed[key]:
                    confirmed.append(path)
                    completed[key] -= 1
                elif pending[key]:
                    submitted.append(path)
                    pending[key] -= 1
            if (requested and len(confirmed) + len(submitted) == len(requested)
                    and not any(completed.values()) and not any(pending.values())
                    and state == ("submitted" if submitted else "confirmed")):
                return cls(state, confirmed_items=tuple(confirmed), submitted_items=tuple(submitted),
                           message=message, request_id=request_id)
            if confirmed or submitted:
                code = code if code == "wechat_rejected" else "send_unconfirmed"
                return cls("partial", code, tuple(confirmed), message, request_id, submitted_items=tuple(submitted))
            state = "uncertain"
        if state == "wechat_rejected" or (state is None and code == "wechat_rejected"):
            return cls("wechat_rejected", "wechat_rejected", message=message, request_id=request_id)
        if state == "uncertain" or details.get("send_unconfirmed") is True or response.get("status") in ("success", "成功"):
            return cls("uncertain", "send_unconfirmed", message=message, request_id=request_id)
        return cls("failed", code or "send_failed", message=message, request_id=request_id)
