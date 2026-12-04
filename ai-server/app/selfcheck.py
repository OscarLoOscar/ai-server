"""python -m app.selfcheck"""
from __future__ import annotations

import os
import tempfile
from datetime import date, timedelta
from pathlib import Path


def main() -> int:
    from app.auth import JWT_TTL, AttemptLimit
    from app.config import get_settings
    from app.store import AuthError, Store, hash_key

    assert JWT_TTL == 36000
    lim = AttemptLimit()
    lim.clock = lambda: 0
    ip = "203.0.113.8"
    for i in range(4):
        lim.clock = lambda i=i: float(i)
        assert lim.fail(ip) is False
    lim.clock = lambda: 4
    assert lim.fail(ip) is True
    assert lim.is_locked(ip, 4)
    assert not lim.is_locked(ip, 64)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        keys = root / "keys.json"
        audit = root / "audit.json"
        os.environ["KEYS_PATH"] = str(keys)
        os.environ["AUDIT_PATH"] = str(audit)
        os.environ["DATABASE_URL"] = f"sqlite:///{root / 'app.db'}"
        os.environ["DOCS_DIR"] = str(root / "docs")
        os.environ["SQL_DATABASE_PATH"] = str(root / "company.sqlite")
        os.environ["CHROMA_PATH"] = str(root / "chroma")
        os.environ["JWT_SECRET"] = "selfcheck-selfcheck-selfcheck-key"
        os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:9"
        get_settings.cache_clear()
        from app.db import reset_engine

        reset_engine()
        plain = "selfcheck-plain-token"
        today = date.today()
        store = Store(keys, audit)
        store._save(
            [
                {
                    "id": "1",
                    "staff_name": "Ada",
                    "key_hash": hash_key(plain),
                    "expires_at": "—",
                    "status": "active",
                    "created_at": today.isoformat(),
                    "resigned": "no",
                    "last_day": "—",
                },
                {
                    "id": "2",
                    "staff_name": "Bo",
                    "key_hash": hash_key("other"),
                    "expires_at": (today - timedelta(days=1)).isoformat(),
                    "status": "active",
                    "created_at": today.isoformat(),
                    "resigned": "no",
                    "last_day": "—",
                },
            ]
        )
        assert store.verify(plain, today)["staff_name"] == "Ada"
        try:
            store.verify("missing", today)
            raise SystemExit("unknown key should fail")
        except AuthError as exc:
            assert exc.code == "invalid"
        try:
            store.verify("other", today)
            raise SystemExit("expired key should fail")
        except AuthError as exc:
            assert exc.code == "expired"
        text = keys.read_text(encoding="utf-8")
        assert plain not in text
        assert hash_key(plain) in text

        from fastapi.testclient import TestClient

        from app.auth import get_limiter
        from app.main import create_app

        get_limiter().reset()
        with TestClient(create_app()) as client:
            for i in range(4):
                res = client.post("/api/login", json={"token": f"bad-{i}"})
                assert res.status_code == 401, res.text
            locked = client.post("/api/login", json={"token": "bad-final"})
            assert locked.status_code == 429
            assert locked.json()["error"] == "locked"
            ok = client.post("/api/login", json={"token": plain})
            assert ok.status_code == 200, ok.text
            payload = ok.json()
            assert payload["exp"] - __import__("jwt").decode(payload["access_token"], "selfcheck-selfcheck-selfcheck-key", algorithms=["HS256"])["iat"] == 36000
            assert "httponly" in ok.headers["set-cookie"].lower()
            audit_text = audit.read_text(encoding="utf-8")
            assert plain not in audit_text
            assert "bad-" not in audit_text
            assert "login_ok" in audit_text
            assert "locked" in audit_text
    print("ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
