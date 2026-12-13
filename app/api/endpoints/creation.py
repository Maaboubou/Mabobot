"""Manage Google Flow in the host Chrome via loopback or verified Tailscale Serve."""

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ConfigDict

from app.models.base import get_db
from app.models.user_permission import WeChatUser
from app.services.creation.store import Store, CreationError, CreationPolicy
from app.services.creation import flow
from app.services.terminal_access import discover_serve_origins, origin_key, verified_console_origin


def console_origin(request: Request):
    try:
        return verified_console_origin(request, discover_serve_origins)
    except (AttributeError, ValueError, TypeError, KeyError, IndexError):
        raise HTTPException(403, "请通过本机或当前节点的 Tailscale Serve 控制台管理创作与助手能力") from None


def console_access(request: Request):
    expected = console_origin(request)
    origin = request.headers.get("origin")
    try:
        if (
            request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none")
            or (origin is not None and origin_key(origin) != expected)
            or (origin is None and request.method != "GET")
        ):
            raise ValueError()
    except ValueError:
        raise HTTPException(403, "请在同一控制台页面管理创作与助手能力") from None
    return expected


router = APIRouter()


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: int = Field(ge=0)


class Preferences(Revision):
    enabled: bool
    chats: list[int]
    percent: int = Field(ge=1, le=100)
    visuals: bool
    policy: CreationPolicy | None = None


@router.get("")
def settings(db=Depends(get_db), _=Depends(console_access)):
    store = Store()
    data = store.settings()
    granted = data.pop("grants")
    users = db.query(WeChatUser).order_by(WeChatUser.chat_name).all()
    account = data.pop("account")
    connected = bool(account)
    data["video_connected"] = bool(connected and store.binding(account)[1])
    return {
        **data,
        "policy": store.policy(),
        "balances": store.cached_balances(account),
        "connected": connected,
        "chats": [
            {
                "id": user.id,
                "name": user.chat_name,
                "group": user.is_group,
                "allowed": user.codex_scope_key in granted,
                "active": bool(user.assistant_enabled and user.listening_enabled),
            }
            for user in users
            if user.codex_scope_key
        ],
    }


@router.put("")
def configure(payload: Preferences, db=Depends(get_db), _=Depends(console_access)):
    chats = db.query(WeChatUser).filter(WeChatUser.id.in_(payload.chats)).all()
    if len(chats) != len(payload.chats) or any(not row.codex_scope_key for row in chats):
        raise HTTPException(409, "聊天范围已变化，请刷新后重试")
    try:
        Store().configure(
            payload.revision,
            payload.enabled,
            [row.codex_scope_key for row in chats],
            payload.percent,
            payload.visuals,
            payload.policy,
        )
    except CreationError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"saved": True}


def browser(action):
    try:
        return flow.run(action)
    except CreationError as exc:
        raise HTTPException(503, str(exc)) from None


@router.post("/open")
def open_tabs(_=Depends(console_access)):
    return browser(None)


@router.post("/check")
def check(_=Depends(console_access)):
    status = browser(flow.probe)
    store = Store()
    account = store.settings()["account"]
    budgets = store.budgets(account, status)
    music, video = status.pop("music_key"), status.pop("video_key")
    saved_music, saved_video = store.binding(account) if account else ("", "")
    return {
        **status,
        "budgets": budgets,
        "balances": store.cached_balances(account),
        "music": bool(music),
        "video": bool(video),
        "changed": bool(
            account and ((music and music != saved_music) or (saved_video and video and video != saved_video))
        ),
    }


@router.post("/connect")
def connect(payload: Revision, _=Depends(console_access)):
    status = browser(flow.probe)
    if not status["music_key"]:
        raise HTTPException(409, status.get("music_error") or "暂时无法核对 Flow Music 账号。")
    try:
        store = Store()
        current = store.settings()
        if current["account"] and store.binding(current["account"])[1] and not status["video_key"]:
            raise CreationError("暂时无法确认 Google Flow 身份，已保留原绑定，请检查登录。")
        store.connect(
            payload.revision,
            status["music_key"],
            status["video_key"],
            status["credits"],
            status["video_credits"],
        )
    except CreationError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"connected": True, "credits": status["credits"], "video_credits": status["video_credits"]}


@router.post("/disconnect")
def disconnect(payload: Revision, _=Depends(console_access)):
    try:
        Store().connect(payload.revision)
    except CreationError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"disconnected": True}
