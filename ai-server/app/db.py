from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import Boolean, Integer, String, Text, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

_engine = None
_Session = None


class Base(DeclarativeBase):
    pass


class Agent(Base):
    __tablename__ = "agents"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    system_prompt: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(80))
    tools: Mapped[str] = mapped_column(Text, default="[]")
    knowledge_sources: Mapped[str] = mapped_column(Text, default="[]")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)


class Conversation(Base):
    __tablename__ = "conversations"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    staff_name: Mapped[str] = mapped_column(String(80), index=True)
    token_id: Mapped[int] = mapped_column(Integer, index=True)
    title: Mapped[str] = mapped_column(String(80), default="新對話")
    agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[str] = mapped_column(String(40))
    updated_at: Mapped[str] = mapped_column(String(40), index=True)


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    conversation_id: Mapped[str] = mapped_column(String(64), index=True)
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text, default="")
    sources_json: Mapped[str] = mapped_column(Text, default="[]")
    created_at: Mapped[str] = mapped_column(String(40), index=True)


def as_list(raw: str | None) -> list:
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def now_stamp() -> str:
    return datetime.now().isoformat(timespec="microseconds")


ASSISTANT_PROMPT = (
    "你係 POPO 公司內部助手。\n"
    "規則：\n"
    "1. 問公司政策、年假、病假、報銷、員工手冊 → 先用 search_docs。\n"
    "2. 問員工、部門、職位、人數、名單 → 先用 query_sql（staff 表）。\n"
    "3. 問銷售、產品、金額、區域、月份、Excel → 先用 query_excel 或 query_sql（sales 表）。\n"
    "4. 未用工具查過，唔好答「唔知道」。\n"
    "5. 部門名用簡寫：工程、銷售、人事；用戶講「人事部」即係「人事」。\n"
    "6. 只根據工具結果同【資料】回答，唔好作數。"
)

REASON_PROMPT = (
    "你係 POPO 公司推理助手。只可以用 query_sql 查 staff / sales 資料；"
    "唔會查 PDF / Excel。問員工、部門、銷售數字要先查 SQL，再按結果推理回答。"
)


def stock_agents(settings) -> list[dict]:
    return [
        {
            "id": "default",
            "name": "公司助手",
            "system_prompt": ASSISTANT_PROMPT,
            "model": settings.llm_model,
            "tools": ["rag", "excel", "sql"],
            "knowledge_sources": ["pdf", "excel", "sql"],
            "is_default": True,
        },
        {
            "id": "reason",
            "name": "長推理",
            "system_prompt": REASON_PROMPT,
            "model": settings.reasoning_model,
            "tools": ["sql"],
            "knowledge_sources": ["sql"],
            "is_default": False,
        },
        {
            "id": "qwen3-32b",
            "name": "公司助手 32B",
            "system_prompt": ASSISTANT_PROMPT,
            "model": "qwen3:32b",
            "tools": ["rag", "excel", "sql"],
            "knowledge_sources": ["pdf", "excel", "sql"],
            "is_default": False,
        },
    ]


def seed(db) -> None:
    from app.config import get_settings

    for spec in stock_agents(get_settings()):
        row = db.get(Agent, spec["id"])
        if row is None:
            db.add(
                Agent(
                    id=spec["id"],
                    name=spec["name"],
                    system_prompt=spec["system_prompt"],
                    model=spec["model"],
                    tools=json.dumps(spec["tools"]),
                    knowledge_sources=json.dumps(spec["knowledge_sources"]),
                    is_default=spec["is_default"],
                )
            )
        else:
            row.model = spec["model"]
            row.name = spec["name"]
            row.system_prompt = spec["system_prompt"]
            row.tools = json.dumps(spec["tools"])
            row.knowledge_sources = json.dumps(spec["knowledge_sources"])
            row.is_default = spec["is_default"]
    db.commit()


def reset_engine() -> None:
    global _engine, _Session
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _Session = None


def init_db() -> None:
    global _engine, _Session
    if _Session is not None:
        return
    from pathlib import Path

    from app.config import get_settings

    url = get_settings().database_url
    connect: dict = {}
    if url.startswith("sqlite"):
        connect = {"check_same_thread": False, "timeout": 30}
        if url.startswith("sqlite:///") and not url.endswith(":memory:"):
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    _engine = create_engine(url, connect_args=connect, pool_pre_ping=True)
    if _engine.dialect.name == "sqlite":

        @event.listens_for(_engine, "connect")
        def _fk(dbapi, _connection_record):
            cur = dbapi.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    Base.metadata.create_all(_engine)
    _Session = sessionmaker(bind=_engine, expire_on_commit=False)
    db = _Session()
    try:
        seed(db)
    finally:
        db.close()


def db_session():
    init_db()
    db = _Session()
    try:
        yield db
    finally:
        db.close()
