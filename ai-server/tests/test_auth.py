from __future__ import annotations

import time

import jwt

from app.auth import JWT_TTL, AttemptLimit, get_limiter
from tests.conftest import write_keys


def test_window_and_reset():
    lim = AttemptLimit()
    ip = "203.0.113.9"
    for i in range(4):
        lim.clock = lambda i=i: float(i)
        assert lim.fail(ip) is False
    lim.clock = lambda: 100
    assert lim.fail(ip) is False
    assert not lim.is_locked(ip, 100)

    lim.reset()
    for i in range(4):
        lim.clock = lambda i=i: 1000.0 + i
        assert lim.fail(ip) is False
    lim.clock = lambda: 1004
    assert lim.fail(ip) is True
    assert lim.is_locked(ip, 1004)
    assert lim.is_locked(ip, 1063)
    lim.succeed(ip)
    assert lim.is_locked(ip, 1010)
    assert not lim.is_locked(ip, 1064)


def test_login_jwt_and_cookie(api):
    res = api.client.post("/api/login", json={"token": api.good})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["staff_name"] == "Ada"
    assert body["token_id"] == 1
    payload = jwt.decode(body["access_token"], "test-secret-test-secret-test-secret!", algorithms=["HS256"])
    assert payload["exp"] - payload["iat"] == JWT_TTL == 36000
    assert payload["sub"] == "Ada"
    assert payload["kid"] == 1
    cookie = res.headers["set-cookie"].lower()
    assert "session=" in cookie
    assert "httponly" in cookie
    me = api.client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["staff_name"] == "Ada"
    api.client.cookies.clear()
    bearer = api.client.get("/api/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert bearer.status_code == 200
    text = api.keys.read_text(encoding="utf-8")
    audit = api.audit.read_text(encoding="utf-8")
    assert api.good not in text
    assert api.good not in audit
    assert "login_ok" in audit


def test_logout_discards_session(api):
    assert api.client.post("/api/login", json={"token": api.good}).status_code == 200
    assert api.client.post("/api/logout").status_code == 200
    me = api.client.get("/api/me")
    assert me.status_code == 401


def test_invalid_revoked_expired_left(api):
    invalid = api.client.post("/api/login", json={"token": "   "})
    assert invalid.status_code == 401
    assert invalid.json() == {"error": "invalid", "message": "無效 key"}
    revoked = api.client.post("/api/login", json={"token": api.revoked})
    assert revoked.status_code == 401
    assert revoked.json()["error"] == "revoked"
    assert revoked.json()["message"] == "key 已撤銷"
    expired = api.client.post("/api/login", json={"token": api.expired})
    assert expired.status_code == 401
    assert expired.json()["message"] == "key 已過期"
    left = api.client.post("/api/login", json={"token": api.left})
    assert left.status_code == 401
    assert left.json()["error"] == "revoked"
    audit = api.audit.read_text(encoding="utf-8")
    assert api.revoked not in audit
    assert api.expired not in audit
    assert api.left not in audit
    assert "login_fail" in audit


def test_expiry_day_and_future_last_day_still_work(api):
    today = api.client.post("/api/login", json={"token": api.today})
    assert today.status_code == 200
    assert today.json()["staff_name"] == "Gus"
    api.client.post("/api/logout")
    future = api.client.post("/api/login", json={"token": api.future})
    assert future.status_code == 200, future.text
    assert future.json()["staff_name"] == "Fay"


def test_lockout_keeps_correct_token(api):
    for i in range(4):
        res = api.client.post("/api/login", json={"token": f"guess-{i}"})
        assert res.status_code == 401
        assert res.json()["error"] == "invalid"
    locked = api.client.post("/api/login", json={"token": "guess-5"})
    assert locked.status_code == 429
    assert locked.json() == {"error": "locked", "message": "失敗太多次，等 60 秒再試"}
    ok = api.client.post("/api/login", json={"token": api.good})
    assert ok.status_code == 200
    again = api.client.post("/api/login", json={"token": "guess-6"})
    assert again.status_code == 429
    audit = api.audit.read_text(encoding="utf-8")
    assert "guess-" not in audit
    assert api.good not in audit
    assert "locked" in audit


def test_success_breaks_the_streak(api):
    limiter = get_limiter()
    clock = {"now": 2_000_000.0}
    limiter.clock = lambda: clock["now"]
    for i in range(4):
        res = api.client.post("/api/login", json={"token": f"nope-{i}"})
        assert res.status_code == 401
        clock["now"] += 1
    ok = api.client.post("/api/login", json={"token": api.good})
    assert ok.status_code == 200
    api.client.post("/api/logout")
    for i in range(4):
        res = api.client.post("/api/login", json={"token": f"later-{i}"})
        assert res.status_code == 401, res.text
        clock["now"] += 1
    audit = api.audit.read_text(encoding="utf-8")
    assert "nope-" not in audit
    assert "later-" not in audit


def test_revoke_hits_existing_jwt(api):
    assert api.client.post("/api/login", json={"token": api.good}).status_code == 200
    api.rows[0]["status"] = "revoked"
    write_keys(api.keys, api.rows)
    me = api.client.get("/api/me")
    assert me.status_code == 401
    assert me.json()["error"] == "revoked"


def test_session_expired(api):
    past = int(time.time()) - 20
    token = jwt.encode(
        {"sub": "Ada", "kid": 1, "iat": past - JWT_TTL, "exp": past},
        "test-secret-test-secret-test-secret!",
        algorithm="HS256",
    )
    api.client.cookies.set("session", token)
    me = api.client.get("/api/me")
    assert me.status_code == 401
    assert me.json()["error"] == "session_expired"
