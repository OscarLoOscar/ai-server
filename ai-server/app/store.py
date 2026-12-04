"""Shared Website 1 token store. Plaintext keys are never written."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from datetime import date, datetime
from pathlib import Path


class AuthError(Exception):
    def __init__(self, code: str, staff: str = "—"):
        self.code = code
        self.staff = staff
        super().__init__(code)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def parse_date(value: str | None) -> date | None:
    if value is None:
        return None
    text = str(value).strip()
    if text in ("", "—", "-", "null", "None"):
        return None
    return date.fromisoformat(text)


def _eq(a: str, b: str) -> bool:
    if len(a) != len(b):
        return False
    return hmac.compare_digest(a, b)


def _apply_calendar(row: dict[str, str], today: date) -> None:
    if row.get("resigned") != "yes":
        return
    last = parse_date(row.get("last_day"))
    if last and today >= last:
        row["status"] = "revoked"
    elif last and today < last and row.get("status") == "revoked":
        row["status"] = "active"


def _lock(path: Path):
    import fcntl

    digest = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]
    fh = open(f"/tmp/ai-server-{digest}.lock", "a+")
    fcntl.flock(fh, fcntl.LOCK_EX)
    return fh


def _unlock(fh) -> None:
    import fcntl

    fcntl.flock(fh, fcntl.LOCK_UN)
    fh.close()


class Store:
    def __init__(self, keys_path: Path, audit_path: Path):
        self.keys_path = Path(keys_path)
        self.audit_path = Path(audit_path)

    def _load(self) -> list[dict[str, str]]:
        if not self.keys_path.exists():
            return []
        try:
            data = json.loads(self.keys_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return []
        if not isinstance(data, list):
            return []
        rows = []
        for raw in data:
            if not isinstance(raw, dict) or "key_hash" not in raw or "staff_name" not in raw:
                continue
            raw.setdefault("id", "0")
            raw.setdefault("expires_at", "—")
            raw.setdefault("status", "active")
            raw.setdefault("created_at", "—")
            raw.setdefault("resigned", "no")
            raw.setdefault("last_day", "—")
            rows.append(raw)
        return rows

    def _save(self, rows: list[dict[str, str]]) -> None:
        self.keys_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.keys_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.keys_path)

    def audit(self, event: str, staff: str, detail: str) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        lock = _lock(self.audit_path)
        try:
            entries: list[dict] = []
            if self.audit_path.exists():
                try:
                    data = json.loads(self.audit_path.read_text(encoding="utf-8"))
                    if isinstance(data, list):
                        entries = data
                except (json.JSONDecodeError, OSError):
                    entries = []
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            entries.append({"time": stamp, "event": event, "staff": staff, "detail": detail})
            tmp = self.audit_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.audit_path)
        finally:
            _unlock(lock)

    def sync(self, today: date | None = None) -> list[dict[str, str]]:
        today = today or date.today()
        changed: list[dict[str, str]] = []
        lock = _lock(self.keys_path)
        try:
            rows = self._load()
            for row in rows:
                before = row["status"]
                _apply_calendar(row, today)
                if row["status"] != before:
                    changed.append(row)
            if changed:
                self._save(rows)
        finally:
            _unlock(lock)
        for row in changed:
            self.audit("auto_revoke", row["staff_name"], f"id={row['id']} last_day={row['last_day']}")
        return rows

    def _judge(self, row: dict[str, str], today: date) -> dict:
        staff = row["staff_name"]
        if row["status"] != "active":
            raise AuthError("revoked", staff)
        exp = parse_date(row.get("expires_at"))
        if exp and today > exp:
            raise AuthError("expired", staff)
        return {"staff_name": staff, "id": int(row["id"]) if str(row["id"]).isdigit() else 0}

    def verify(self, key: str, today: date | None = None) -> dict:
        key = (key or "").strip()
        if not key:
            raise AuthError("invalid")
        today = today or date.today()
        digest = hash_key(key)
        rows = self.sync(today)
        row = next((r for r in rows if _eq(r["key_hash"], digest)), None)
        if row is None:
            raise AuthError("invalid")
        return self._judge(row, today)

    def get_active(self, token_id: int, today: date | None = None) -> dict:
        today = today or date.today()
        rows = self.sync(today)
        row = next((r for r in rows if str(r["id"]) == str(token_id)), None)
        if row is None:
            raise AuthError("invalid")
        return self._judge(row, today)


def get_store() -> Store:
    from app.config import get_settings

    settings = get_settings()
    return Store(settings.keys_path, settings.audit_path)
