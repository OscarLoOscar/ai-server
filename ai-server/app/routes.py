from __future__ import annotations

import asyncio
import json
import logging
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from app.auth import SESSION, MESSAGES, AuthUser, client_ip, current_user, get_limiter, issue_token
from app.config import JWT_TTL, get_settings
from app.db import Agent, Conversation, Message, as_list, db_session, now_stamp
from app.errors import APIError, ServiceDown
from app.ollama_client import model_ready
from app.rag import engine
from app.store import AuthError, get_store

log = logging.getLogger("ai-server")
router = APIRouter()


class LoginIn(BaseModel):
    token: str = ""


class ConvIn(BaseModel):
    title: str | None = None
    agent_id: str | None = None


class ConvPatch(BaseModel):
    title: str | None = None
    agent_id: str | None = None


class ChatIn(BaseModel):
    conversation_id: str
    message: str = ""


def _id() -> str:
    return uuid.uuid4().hex


def _conv_out(row: Conversation) -> dict:
    return {
        "id": row.id,
        "title": row.title,
        "agent_id": row.agent_id,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _agent_out(row: Agent) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "system_prompt": row.system_prompt,
        "model": row.model,
        "tools": as_list(row.tools),
        "knowledge_sources": as_list(row.knowledge_sources),
        "is_default": bool(row.is_default),
    }


def _owned(db, conv_id: str, user: AuthUser) -> Conversation:
    row = (
        db.query(Conversation)
        .filter(
            Conversation.id == conv_id,
            Conversation.staff_name == user.staff_name,
        )
        .one_or_none()
    )
    if row is None:
        raise APIError(404, "missing", "搵唔到呢個對話")
    return row


def _sources(raw: str) -> list:
    data = as_list(raw)
    return data if isinstance(data, list) else []


@router.post("/login")
def login(body: LoginIn, request: Request):
    ip = client_ip(request)
    limiter = get_limiter()
    now = limiter.clock()
    store = get_store()
    try:
        user = store.verify(body.token)
    except AuthError as exc:
        if limiter.is_locked(ip, now):
            store.audit("locked", exc.staff, exc.code)
            return JSONResponse(
                {"error": "locked", "message": MESSAGES["locked"]},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        locked_now = limiter.fail(ip, now)
        store.audit("login_fail", exc.staff, exc.code)
        if locked_now:
            store.audit("locked", exc.staff, "threshold")
            return JSONResponse(
                {"error": "locked", "message": MESSAGES["locked"]},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        return JSONResponse(
            {"error": exc.code, "message": MESSAGES.get(exc.code, MESSAGES["invalid"])},
            status_code=401,
        )
    limiter.succeed(ip)
    token, exp = issue_token(user["staff_name"], user["id"])
    store.audit("login_ok", user["staff_name"], "jwt")
    response = JSONResponse(
        {
            "staff_name": user["staff_name"],
            "token_id": user["id"],
            "exp": exp,
            "access_token": token,
        }
    )
    response.set_cookie(
        SESSION,
        token,
        httponly=True,
        samesite="lax",
        max_age=JWT_TTL,
        path="/",
        secure=get_settings().cookie_secure,
    )
    return response


@router.post("/logout")
def logout():
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION, path="/")
    return response


@router.get("/me")
def me(user: AuthUser = Depends(current_user)):
    return {"staff_name": user.staff_name, "token_id": user.token_id, "exp": user.exp}


@router.get("/health")
async def health():
    from app import ollama_client

    settings = get_settings()
    detail = {"ollama": "", "vector_store": ""}
    try:
        models = await ollama_client.list_models()
        ollama = "ok"
    except ServiceDown as exc:
        models = []
        ollama = "down"
        detail["ollama"] = str(exc)
    vector, vector_detail = engine.vector_status()
    detail["vector_store"] = vector_detail
    names = [settings.llm_model, settings.reasoning_model, settings.embed_model]
    return {
        "backend": "ok",
        "ollama": ollama,
        "vector_store": vector,
        "llm_model": settings.llm_model,
        "reasoning_model": settings.reasoning_model,
        "embed_model": settings.embed_model,
        "num_ctx": settings.num_ctx,
        "models_present": {name: model_ready(models, name) for name in names},
        "detail": detail,
    }


@router.get("/metrics")
def metrics(user: AuthUser = Depends(current_user)):
    del user
    return engine.metrics()


@router.get("/agents")
def agents(user: AuthUser = Depends(current_user), db=Depends(db_session)):
    del user
    rows = db.query(Agent).order_by(Agent.is_default.desc(), Agent.name.asc()).all()
    return [_agent_out(row) for row in rows]


@router.post("/conversations")
def create_conversation(body: ConvIn, user: AuthUser = Depends(current_user), db=Depends(db_session)):
    title = (body.title or "").strip() or "新對話"
    if len(title) > 80:
        raise APIError(400, "bad_request", "對話名太長")
    agent_id = None
    if body.agent_id:
        if db.get(Agent, body.agent_id) is None:
            raise APIError(400, "bad_request", "搵唔到呢個 agent")
        agent_id = body.agent_id
    stamp = now_stamp()
    row = Conversation(
        id=_id(),
        staff_name=user.staff_name,
        token_id=user.token_id,
        title=title,
        agent_id=agent_id,
        created_at=stamp,
        updated_at=stamp,
    )
    db.add(row)
    db.commit()
    return _conv_out(row)


@router.get("/conversations")
def list_conversations(user: AuthUser = Depends(current_user), db=Depends(db_session)):
    rows = (
        db.query(Conversation)
        .filter(Conversation.staff_name == user.staff_name)
        .order_by(Conversation.updated_at.desc())
        .limit(100)
        .all()
    )
    return [_conv_out(row) for row in rows]


@router.patch("/conversations/{conv_id}")
def patch_conversation(conv_id: str, body: ConvPatch, user: AuthUser = Depends(current_user), db=Depends(db_session)):
    row = _owned(db, conv_id, user)
    if "title" in body.model_fields_set:
        title = (body.title or "").strip()
        if not title:
            raise APIError(400, "bad_request", "請填對話名")
        if len(title) > 80:
            raise APIError(400, "bad_request", "對話名太長")
        row.title = title
    if "agent_id" in body.model_fields_set:
        if not body.agent_id:
            row.agent_id = None
        elif db.get(Agent, body.agent_id) is None:
            raise APIError(400, "bad_request", "搵唔到呢個 agent")
        else:
            row.agent_id = body.agent_id
    row.updated_at = now_stamp()
    db.commit()
    return _conv_out(row)


@router.delete("/conversations/{conv_id}")
def delete_conversation(conv_id: str, user: AuthUser = Depends(current_user), db=Depends(db_session)):
    row = _owned(db, conv_id, user)
    db.query(Message).filter(Message.conversation_id == row.id).delete()
    db.delete(row)
    db.commit()
    return Response(status_code=204)


@router.get("/conversations/{conv_id}/messages")
def messages(conv_id: str, user: AuthUser = Depends(current_user), db=Depends(db_session)):
    row = _owned(db, conv_id, user)
    items = db.query(Message).filter(Message.conversation_id == row.id).order_by(Message.created_at.asc()).all()
    return [
        {
            "id": item.id,
            "role": item.role,
            "content": item.content,
            "sources": _sources(item.sources_json),
            "created_at": item.created_at,
        }
        for item in items
    ]


@router.post("/ingest")
async def ingest(user: AuthUser = Depends(current_user)):
    try:
        result = await asyncio.to_thread(engine.ingest)
    except ServiceDown as exc:
        raise APIError(503, "unavailable", str(exc)) from exc
    except Exception as exc:
        log.exception("ingest failed")
        raise APIError(503, "unavailable", f"索引失敗：{exc}") from exc
    get_store().audit("ingest", user.staff_name, f"chunks={result.get('chunks', 0)}")
    return result


@router.post("/chat")
async def chat(body: ChatIn, request: Request, user: AuthUser = Depends(current_user), db=Depends(db_session)):
    message = (body.message or "").strip()
    if not message:
        raise APIError(400, "bad_request", "請輸入訊息")
    if len(message) > 8000:
        raise APIError(400, "bad_request", "訊息太長")
    conv = _owned(db, body.conversation_id, user)
    agent_row = db.get(Agent, conv.agent_id) if conv.agent_id else None
    if agent_row is None:
        agent_row = db.query(Agent).filter(Agent.is_default.is_(True)).one_or_none() or db.query(Agent).first()
    if agent_row is None:
        raise APIError(500, "error", "未有 agent")
    prior = db.query(Message).filter(Message.conversation_id == conv.id).order_by(Message.created_at.asc()).all()
    history = [{"role": item.role, "content": item.content} for item in prior][-20:]
    if conv.title in {"", "新對話"}:
        conv.title = message.replace("\n", " ").strip()[:24] or "新對話"
    stamp = now_stamp()
    db.add(
        Message(
            id=_id(),
            conversation_id=conv.id,
            role="user",
            content=message,
            sources_json="[]",
            created_at=stamp,
        )
    )
    conv.updated_at = stamp
    title = conv.title
    conv_id = conv.id
    agent_payload = {
        "name": agent_row.name,
        "system_prompt": agent_row.system_prompt,
        "model": agent_row.model,
        "tools": as_list(agent_row.tools),
        "knowledge_sources": as_list(agent_row.knowledge_sources),
    }
    db.commit()
    get_store().audit("chat", user.staff_name, f"conv={conv_id} q={message[:80]}")

    async def events():
        parts: list[str] = []
        sources: list = []
        try:
            async for kind, payload in engine.stream_reply(message=message, history=history, agent=agent_payload):
                if await request.is_disconnected():
                    break
                if kind == "token":
                    parts.append(str(payload))
                    yield {"event": "token", "data": json.dumps({"text": payload}, ensure_ascii=False)}
                elif kind == "thinking":
                    yield {"event": "thinking", "data": json.dumps({"text": payload}, ensure_ascii=False)}
                elif kind == "sources":
                    sources = [
                        {
                            "file": item.get("file"),
                            "snippet": item.get("snippet", ""),
                            "score": item.get("score", 0),
                        }
                        for item in (payload or [])
                    ]
                    yield {"event": "sources", "data": json.dumps({"sources": sources}, ensure_ascii=False)}
                elif kind == "status":
                    yield {"event": "status", "data": json.dumps({"text": str(payload)}, ensure_ascii=False)}
        except ServiceDown as exc:
            yield {"event": "error", "data": json.dumps({"message": str(exc)}, ensure_ascii=False)}
        except Exception:
            log.exception("chat stream failed")
            yield {"event": "error", "data": json.dumps({"message": "聊天出錯，請再試。"}, ensure_ascii=False)}
        finally:
            text = "".join(parts).strip()
            if text or sources:
                try:
                    row = db.get(Conversation, conv_id)
                    db.add(
                        Message(
                            id=_id(),
                            conversation_id=conv_id,
                            role="assistant",
                            content=text,
                            sources_json=json.dumps(sources, ensure_ascii=False),
                            created_at=now_stamp(),
                        )
                    )
                    if row is not None:
                        row.updated_at = now_stamp()
                    db.commit()
                except Exception:
                    log.exception("save assistant failed")
                    db.rollback()
            yield {
                "event": "done",
                "data": json.dumps({"ok": True, "title": title, "conversation_id": conv_id}, ensure_ascii=False),
            }

    return EventSourceResponse(
        events(),
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
