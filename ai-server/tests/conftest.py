from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

GOOD = "plain-token-DO-NOT-LOG"
REVOKED = "revoked-token-value"
EXPIRED = "expired-token-value"
LEFT = "left-token-value"
FUTURE = "future-token-value"
TODAY = "today-token-value"
ED = "ed-token-value"


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def write_keys(path, rows) -> None:
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def sample_rows():
    today = date.today()
    created = today.isoformat()
    base = {
        "expires_at": "—",
        "status": "active",
        "created_at": created,
        "resigned": "no",
        "last_day": "—",
    }
    specs = [
        ("1", "Ada", GOOD, {}),
        ("2", "Bo", REVOKED, {"status": "revoked"}),
        ("3", "Cy", EXPIRED, {"expires_at": (today - timedelta(days=1)).isoformat()}),
        ("4", "Dee", LEFT, {"resigned": "yes", "last_day": today.isoformat()}),
        ("5", "Ed", ED, {}),
        ("6", "Fay", FUTURE, {"resigned": "yes", "last_day": (today + timedelta(days=1)).isoformat()}),
        ("7", "Gus", TODAY, {"expires_at": today.isoformat()}),
    ]
    rows = []
    for key_id, name, token, extra in specs:
        row = dict(base)
        row.update({"id": key_id, "staff_name": name, "key_hash": _hash(token)}, **extra)
        rows.append(row)
    return rows


@pytest.fixture(autouse=True)
def _reset_process():
    yield
    from app.auth import get_limiter
    from app.config import get_settings
    from app.db import reset_engine

    get_settings.cache_clear()
    reset_engine()
    get_limiter().reset()


@pytest.fixture
def api(tmp_path, monkeypatch):
    keys = tmp_path / "keys.json"
    audit = tmp_path / "audit.json"
    rows = sample_rows()
    write_keys(keys, rows)
    monkeypatch.setenv("KEYS_PATH", str(keys))
    monkeypatch.setenv("AUDIT_PATH", str(audit))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'app.db'}")
    monkeypatch.setenv("DOCS_DIR", str(tmp_path / "docs"))
    monkeypatch.setenv("SQL_DATABASE_PATH", str(tmp_path / "company.sqlite"))
    monkeypatch.setenv("CHROMA_PATH", str(tmp_path / "chroma"))
    monkeypatch.setenv("CHROMA_HOST", "")
    monkeypatch.setenv("JWT_SECRET", "test-secret-test-secret-test-secret!")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("AGENT_MODE", "function")
    from app.auth import get_limiter
    from app.config import get_settings
    from app.db import reset_engine
    from app.main import create_app
    from fastapi.testclient import TestClient

    get_settings.cache_clear()
    reset_engine()
    get_limiter().reset()
    with TestClient(create_app()) as client:
        yield SimpleNamespace(
            client=client,
            keys=keys,
            audit=audit,
            rows=rows,
            good=GOOD,
            revoked=REVOKED,
            expired=EXPIRED,
            left=LEFT,
            future=FUTURE,
            today=TODAY,
            ed=ED,
        )
