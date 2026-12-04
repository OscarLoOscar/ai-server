from __future__ import annotations

import hashlib
import time

from app.ollama_client import OllamaDown
from tests.conftest import write_keys


def _login(api, token=None):
    res = api.client.post("/api/login", json={"token": token or api.good})
    assert res.status_code == 200, res.text
    return res


def test_home_has_chat_ui(api):
    res = api.client.get("/")
    assert res.status_code == 200
    for needle in ("貼上你嘅 key", "新對話", "停止生成", "索引公司資料"):
        assert needle in res.text


def test_conversation_crud_and_order(api):
    _login(api)
    agents = api.client.get("/api/agents")
    assert agents.status_code == 200
    ids = [row["id"] for row in agents.json()]
    assert ids[0] == "default"
    assert "reason" in ids
    created = api.client.post("/api/conversations", json={})
    assert created.status_code == 200
    first = created.json()
    assert first["title"] == "新對話"
    assert first["agent_id"] is None
    time.sleep(0.01)
    second = api.client.post("/api/conversations", json={"title": "第二個", "agent_id": "reason"}).json()
    listed = api.client.get("/api/conversations").json()
    assert [row["id"] for row in listed[:2]] == [second["id"], first["id"]]
    renamed = api.client.patch(f"/api/conversations/{first['id']}", json={"title": "年假", "agent_id": "reason"})
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "年假"
    assert renamed.json()["agent_id"] == "reason"
    listed = api.client.get("/api/conversations").json()
    assert listed[0]["id"] == first["id"]
    missing = api.client.patch(f"/api/conversations/{first['id']}", json={"agent_id": "nope"})
    assert missing.status_code == 400
    assert api.client.delete(f"/api/conversations/{second['id']}").status_code == 204
    assert api.client.get(f"/api/conversations/{second['id']}/messages").status_code == 404


def test_chat_stream_citations_and_audit(api, monkeypatch):
    async def fake_stream(*, message, history, agent):
        assert message == "年假有幾多日"
        assert agent["model"]
        yield ("sources", [{"file": "handbook.pdf", "snippet": "每年 14 日年假"}])
        yield ("token", "每年")
        yield ("token", "14日")

    monkeypatch.setattr("app.rag.engine.stream_reply", fake_stream)
    _login(api)
    conv = api.client.post("/api/conversations", json={}).json()
    res = api.client.post("/api/chat", json={"conversation_id": conv["id"], "message": "年假有幾多日"})
    assert res.status_code == 200
    assert "text/event-stream" in res.headers["content-type"]
    assert "handbook.pdf" in res.text
    assert "每年" in res.text
    assert "14日" in res.text
    msgs = api.client.get(f"/api/conversations/{conv['id']}/messages").json()
    assert [row["role"] for row in msgs] == ["user", "assistant"]
    assert msgs[1]["content"] == "每年14日"
    assert msgs[1]["sources"][0]["file"] == "handbook.pdf"
    assert msgs[1]["sources"][0]["snippet"] == "每年 14 日年假"
    listed = api.client.get("/api/conversations").json()
    assert listed[0]["title"] == "年假有幾多日"
    audit = api.audit.read_text(encoding="utf-8")
    assert "chat" in audit
    assert api.good not in audit


def test_conversations_are_scoped_to_the_token(api):
    _login(api)
    conv = api.client.post("/api/conversations", json={"title": "Ada 專用"}).json()
    assert api.client.post("/api/logout").status_code == 200
    _login(api, api.ed)
    assert api.client.delete(f"/api/conversations/{conv['id']}").status_code == 404
    assert api.client.get("/api/conversations").json() == []
    assert api.client.post("/api/logout").status_code == 200
    _login(api)
    assert api.client.get(f"/api/conversations/{conv['id']}/messages").status_code == 200


def test_new_key_for_same_staff_keeps_history(api):
    _login(api)
    conv = api.client.post("/api/conversations", json={"title": "Ada 舊對話"}).json()
    assert api.client.post("/api/logout").status_code == 200

    second = dict(api.rows[0])
    second.update(
        {
            "id": "8",
            "staff_name": "Ada",
            "key_hash": hashlib.sha256(b"ada-second-key").hexdigest(),
            "status": "active",
            "resigned": "no",
            "last_day": "—",
        }
    )
    api.rows.append(second)
    write_keys(api.keys, api.rows)

    res = api.client.post("/api/login", json={"token": "ada-second-key"})
    assert res.status_code == 200, res.text
    assert res.json()["token_id"] == 8
    listed = api.client.get("/api/conversations").json()
    assert [row["id"] for row in listed] == [conv["id"]]
    assert api.client.get(f"/api/conversations/{conv['id']}/messages").status_code == 200


def test_metrics_requires_auth_and_reports(api):
    assert api.client.get("/api/metrics").status_code == 401
    _login(api)
    res = api.client.get("/api/metrics")
    assert res.status_code == 200
    body = res.json()
    assert "embeddings" in body
    assert "models" in body
    assert body["models"]["embed"] == "bge-m3"
    assert "retrieval" in body


def test_health_when_ollama_is_down(api, monkeypatch):
    async def down():
        raise OllamaDown("down")

    monkeypatch.setattr("app.ollama_client.list_models", down)
    res = api.client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    assert body["backend"] == "ok"
    assert body["ollama"] == "down"
    assert body["vector_store"] in {"ok", "down"}
    assert body["llm_model"]
    assert body["embed_model"] == "bge-m3"
    assert body["num_ctx"] == 8192


def test_ingest_requires_login_and_returns_counts(api, monkeypatch):
    monkeypatch.setattr(
        "app.rag.engine.ingest",
        lambda: {"pdfs": 1, "excels": 1, "chunks": 3, "sql_tables": ["sales", "staff"], "warnings": [], "embed_model": "bge-m3"},
    )
    assert api.client.post("/api/ingest").status_code == 401
    _login(api)
    res = api.client.post("/api/ingest")
    assert res.status_code == 200
    assert res.json()["chunks"] == 3
    assert api.good not in api.audit.read_text(encoding="utf-8")


def test_chat_requires_auth(api):
    res = api.client.post("/api/chat", json={"conversation_id": "x", "message": "hi"})
    assert res.status_code == 401
