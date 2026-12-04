"""Key records in JSON files. The plaintext key is never written."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from datetime import date, datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
KEYS_PATH = BASE / "data" / "keys.json"
AUDIT_PATH = BASE / "data" / "audit.json"


class AuthError(Exception):
    def __init__(self, code: str, staff: str = "—"):
        self.code = code
        self.staff = staff
        super().__init__(code)


class AttemptLimit:
    """ponytail: in-memory, one process. Restart clears the window.
    Upgrade: count recent login_fail rows in the audit file."""

    def __init__(self, limit: int = 5, window: int = 60):
        self.limit = limit
        self.window = window
        self._hits: dict[str, list[float]] = {}

    def blocked(self, ip: str, now: float) -> bool:
        self._hits[ip] = [t for t in self._hits.get(ip, []) if now - t < self.window]
        return len(self._hits[ip]) >= self.limit

    def fail(self, ip: str, now: float) -> None:
        self._hits.setdefault(ip, []).append(now)


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")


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


def _lock(path: Path):
    """Cross-process lock shared with Website 2 via the same path hash."""
    import fcntl

    digest = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]
    fh = open(f"/tmp/ai-server-{digest}.lock", "a+")
    fcntl.flock(fh, fcntl.LOCK_EX)
    return fh


def _unlock(fh) -> None:
    import fcntl

    fcntl.flock(fh, fcntl.LOCK_UN)
    fh.close()


def _apply_calendar(row: dict[str, str], today: date) -> None:
    if row.get("resigned") != "yes":
        return
    last = parse_date(row.get("last_day"))
    if last and today >= last:
        row["status"] = "revoked"
    elif last and today < last and row.get("status") == "revoked":
        row["status"] = "active"


class Store:
    # keys.json and audit.json are shared with Website 2. Every read-modify-write
    # path takes the same fcntl lock keyed by the resolved file path.

    def __init__(self, keys_path: Path, audit_path: Path):
        self.keys_path = Path(keys_path)
        self.audit_path = Path(audit_path)

    def load(self) -> list[dict[str, str]]:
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

    def save(self, rows: list[dict[str, str]]) -> None:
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

    @staticmethod
    def _sync_rows(rows: list[dict[str, str]], today: date) -> list[dict[str, str]]:
        changed = []
        for row in rows:
            before = row["status"]
            _apply_calendar(row, today)
            if row["status"] != before:
                changed.append(row)
        return changed

    def sync(self, today: date | None = None) -> list[dict[str, str]]:
        today = today or date.today()
        lock = _lock(self.keys_path)
        try:
            rows = self.load()
            changed = self._sync_rows(rows, today)
            if changed:
                self.save(rows)
        finally:
            _unlock(lock)
        for row in changed:
            self.audit(
                "auto_revoke",
                row["staff_name"],
                f"id={row['id']} last_day={row['last_day']}",
            )
        return rows

    def issue(self, staff_name: str, expires_at: str | None, today: date | None = None) -> dict:
        today = today or date.today()
        name = (staff_name or "").strip()
        if not name:
            raise ValueError("請填員工名")
        if len(name) > 80 or any(ch in name for ch in "|\n\r"):
            raise ValueError("員工名唔可以有 | 或者換行")
        try:
            exp = parse_date(expires_at)
        except ValueError:
            raise ValueError("到期日格式要 YYYY-MM-DD") from None
        key = new_key()
        lock = _lock(self.keys_path)
        try:
            rows = self.load()
            changed = self._sync_rows(rows, today)
            new_id = max((int(r["id"]) for r in rows if str(r["id"]).isdigit()), default=0) + 1
            rows.append(
                {
                    "id": str(new_id),
                    "staff_name": name,
                    "key_hash": hash_key(key),
                    "expires_at": exp.isoformat() if exp else "—",
                    "status": "active",
                    "created_at": today.isoformat(),
                    "resigned": "no",
                    "last_day": "—",
                }
            )
            self.save(rows)
        finally:
            _unlock(lock)
        for row in changed:
            self.audit(
                "auto_revoke",
                row["staff_name"],
                f"id={row['id']} last_day={row['last_day']}",
            )
        self.audit(
            "generate",
            name,
            f"id={new_id} expires={exp.isoformat() if exp else 'none'}",
        )
        return {
            "id": new_id,
            "staff_name": name,
            "key": key,
            "expires_at": exp.isoformat() if exp else None,
        }

    def mark(self, key_id: int, resigned: bool, last_day: str | None, today: date | None = None) -> dict:
        today = today or date.today()
        lock = _lock(self.keys_path)
        try:
            rows = self.load()
            row = next((r for r in rows if str(r["id"]) == str(key_id)), None)
            if row is None:
                raise KeyError(key_id)
            if not resigned:
                row["resigned"] = "no"
                row["last_day"] = "—"
                row["status"] = "active"
                event = "restore"
                detail = f"id={row['id']} status=active"
            else:
                try:
                    last = parse_date(last_day)
                except ValueError:
                    raise ValueError("last day 格式要 YYYY-MM-DD") from None
                if last is None:
                    raise ValueError("tick 咗離職就要填 last day")
                row["resigned"] = "yes"
                row["last_day"] = last.isoformat()
                _apply_calendar(row, today)
                event = "resign"
                detail = f"id={row['id']} last_day={row['last_day']} status={row['status']}"
            self.save(rows)
        finally:
            _unlock(lock)
        self.audit(event, row["staff_name"], detail)
        return row

    def verify(self, key: str, today: date | None = None) -> dict:
        key = (key or "").strip()
        if not key:
            raise AuthError("invalid")
        return self.verify_hash(hash_key(key), today)

    def verify_hash(self, key_hash: str, today: date | None = None) -> dict:
        today = today or date.today()
        rows = self.sync(today)
        row = next((r for r in rows if _eq(r["key_hash"], key_hash)), None)
        if row is None:
            raise AuthError("invalid")
        staff = row["staff_name"]
        if row["status"] != "active":
            raise AuthError("revoked", staff)
        exp = parse_date(row.get("expires_at"))
        if exp and today > exp:
            raise AuthError("expired", staff)
        return {"staff_name": staff, "id": int(row["id"])}


STORE = Store(KEYS_PATH, AUDIT_PATH)
LIMIT = AttemptLimit()
