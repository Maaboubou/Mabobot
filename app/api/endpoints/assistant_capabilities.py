"""Console-only capability settings. No provider keys or chat contents in responses."""

from fastapi import APIRouter, Depends, HTTPException
from app.api.endpoints.creation import Revision, console_access
from app.models.base import get_db
from app.models.user_permission import WeChatUser
from app.services import capability_center as center, capability_runs, gemini_final_reply as gemini
from app.services.creation.store import Store
from app.services.codex_permission_service import CodexPermissionService
from app.services.image_generation_config import resolve_policy

router = APIRouter(dependencies=[Depends(console_access)])


class Preferences(Revision):
    policy: center.Policy
    chats: list[int]


@router.get("")
def overview(db=Depends(get_db)):
    revision, policy, scopes = center.settings()
    creation = Store()
    flow = creation.settings()
    config = gemini._read_global_config(db)
    permissions = CodexPermissionService(db)
    chats = []
    for user in db.query(WeChatUser).order_by(WeChatUser.chat_name).all():
        if not user.codex_scope_key:
            continue
        access = permissions.describe(user)
        reply = gemini.resolve_chat_config(config, gemini.chat_policy(db, user.id))
        final = "执行模型直接回复"
        if reply["enabled"]:
            final = (
                reply["api_model"]
                if reply["provider"] == "api" and reply["api_source"] == "keys"
                else "Gemini · " + reply["provider"]
            )
        image = resolve_policy(chat_id=user.id, db=db)
        images = (
            "引擎原生"
            if image["mode"] == "native"
            else " / ".join(c["model"] for c in image["channels"]) or "未配置渠道"
        )
        chats.append(
            dict(
                id=user.id,
                name=user.chat_name,
                group=user.is_group,
                active=bool(user.assistant_enabled and user.listening_enabled),
                allowed=user.codex_scope_key in scopes,
                creation=bool(flow["account"] and flow["enabled"] and user.codex_scope_key in flow["grants"]),
                final=final,
                images=images,
                online=access["values"]["online_research"],
                online_ready=access["effective"]["online_research"]
                if access["runtime_support"]["checked"]
                else None,
                workspace=access["effective"]["workspace_access"],
            )
        )
    return dict(
        revision=revision,
        policy=policy,
        chats=chats,
        models=list(center.THINKING_LEVELS),
        keys=len(config.get("keys") or []),
        creation=creation.policy(),
        video=bool(flow["visuals"] and flow["account"] and creation.binding(flow["account"])[1]),
        percent=flow["percent"],
    )


@router.put("")
def configure(payload: Preferences, db=Depends(get_db)):
    users = db.query(WeChatUser).filter(WeChatUser.id.in_(payload.chats)).all()
    if len(users) != len(payload.chats) or any(not u.codex_scope_key for u in users):
        raise HTTPException(409, "聊天范围已变化，请刷新后重试")
    try:
        center.configure(payload.revision, payload.policy, [u.codex_scope_key for u in users])
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"saved": True}


@router.get("/runs")
def runs(chat: int | None = None, db=Depends(get_db)):
    query = db.query(WeChatUser.id).filter(WeChatUser.codex_scope_key.isnot(None))
    if chat is not None:
        query = query.filter(WeChatUser.id == chat)
    return {"items": capability_runs.recent([x.id for x in query])}
