from __future__ import annotations

import time
from dataclasses import dataclass

import jwt
from fastapi import Request

from app.config import JWT_TTL, get_settings
from app.errors import APIError
from app.store import AuthError, get_store

SESSION = "session"
MESSAGES = {
    "invalid": "無效 key",
    "revoked": "key 已撤銷",
    "expired": "key 已過期",
    "locked": "失敗太多次，等 60 秒再試",
    "session_expired": "登入已過期，請再貼 key",
    "unauthorized": "未登入",
}


@dataclass
class AuthUser:
    staff_name: str
    token_id: int
    exp: int


class AttemptLimit:
    """Five failures inside 60s lock the IP for 60s. A correct token still passes."""

    def __init__(self) -> None:
        self.clock = time.time
        self._fails: dict[str, list[float]] = {}
        self._until: dict[str, float] = {}

    def reset(self) -> None:
        self._fails.clear()
        self._until.clear()
        self.clock = time.time

    def is_locked(self, ip: str, now: float | None = None) -> bool:
        now = self.clock() if now is None else now
        until = self._until.get(ip)
        if until is None:
            return False
        if now >= until:
            self._until.pop(ip, None)
            self._fails.pop(ip, None)
            return False
        return True

    def fail(self, ip: str, now: float | None = None) -> bool:
        now = self.clock() if now is None else now
        if self.is_locked(ip, now):
            return True
        hits = [t for t in self._fails.get(ip, []) if now - t <= 60]
        hits.append(now)
        self._fails[ip] = hits
        if len(hits) >= 5:
            self._until[ip] = now + 60
            return True
        return False

    def succeed(self, ip: str) -> None:
        self._fails.pop(ip, None)


_LIMIT = AttemptLimit()


def get_limiter() -> AttemptLimit:
    return _LIMIT


def client_ip(request: Request) -> str:
    if get_settings().trust_proxy:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd.strip():
            return fwd.split(",")[0].strip() or "-"
    if request.client and request.client.host:
        return request.client.host
    return "-"


def issue_token(staff_name: str, token_id: int) -> tuple[str, int]:
    now = int(time.time())
    payload = {"sub": staff_name, "kid": token_id, "iat": now, "exp": now + JWT_TTL}
    token = jwt.encode(payload, get_settings().jwt_secret, algorithm="HS256")
    return token, payload["exp"]


def read_token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header[:7].lower() == "bearer ":
        return header[7:].strip()
    return request.cookies.get(SESSION, "") or ""


def current_user(request: Request) -> AuthUser:
    token = read_token(request)
    if not token:
        raise APIError(401, "unauthorized", MESSAGES["unauthorized"])
    try:
        payload = jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        raise APIError(401, "session_expired", MESSAGES["session_expired"]) from None
    except jwt.PyJWTError:
        raise APIError(401, "invalid", MESSAGES["invalid"]) from None
    try:
        kid = int(payload["kid"])
    except (KeyError, TypeError, ValueError):
        raise APIError(401, "invalid", MESSAGES["invalid"]) from None
    try:
        row = get_store().get_active(kid)
    except AuthError as exc:
        raise APIError(401, exc.code, MESSAGES.get(exc.code, MESSAGES["invalid"])) from None
    if row["staff_name"] != payload.get("sub"):
        raise APIError(401, "invalid", MESSAGES["invalid"])
    return AuthUser(staff_name=row["staff_name"], token_id=row["id"], exp=int(payload["exp"]))
