"""python -m portal.selfcheck"""
from __future__ import annotations

import tempfile
from datetime import date
from pathlib import Path

from portal.store import AttemptLimit, Store, hash_key


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "keys.json", Path(tmp) / "audit.json")
        today = date(2026, 11, 11)
        issued = store.issue("Ada Chan", "2026-11-11", today=today)
        text = store.keys_path.read_text(encoding="utf-8")
        assert issued["key"] not in text
        assert hash_key(issued["key"]) in text
        assert store.verify(issued["key"], today)["staff_name"] == "Ada Chan"

        store.mark(issued["id"], True, "2026-11-12", today=today)
        assert store.verify(issued["key"], today)["staff_name"] == "Ada Chan"

        store.mark(issued["id"], True, "2026-11-11", today=today)
        try:
            store.verify(issued["key"], today)
            raise SystemExit("last day should revoke")
        except Exception as exc:
            assert exc.code == "revoked"

        second = store.issue("Bo", None, today=today)
        assert second["expires_at"] is None
        assert store.verify(second["key"], today)["id"] == 2
        try:
            store.verify(second["key"], date(2099, 1, 1))
        except Exception:
            raise SystemExit("empty expiry should stay valid")
        expired = store.issue("Cy", "2026-11-10", today=today)
        try:
            store.verify(expired["key"], today)
            raise SystemExit("past expiry should fail")
        except Exception as exc:
            assert exc.code == "expired"

        try:
            store.verify("not-a-real-key", today)
            raise SystemExit("unknown key should fail")
        except Exception as exc:
            assert exc.code == "invalid"

        store.mark(second["id"], True, "2026-12-01", today=today)
        store.mark(second["id"], False, None, today=today)
        assert store.verify(second["key"], today)["staff_name"] == "Bo"

        audit = store.audit_path.read_text(encoding="utf-8")
        assert "not-a-real-key" not in audit
        assert second["key"] not in audit

    lim = AttemptLimit(limit=2, window=60)
    assert not lim.blocked("a", 0)
    lim.fail("a", 0)
    lim.fail("a", 1)
    assert lim.blocked("a", 2)
    assert not lim.blocked("a", 100)
    print("ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
