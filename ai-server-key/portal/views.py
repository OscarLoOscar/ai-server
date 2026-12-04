from __future__ import annotations

import base64
import hmac
import json
import os
import time
from datetime import date
from functools import wraps

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from portal.store import LIMIT, STORE, AuthError, hash_key

COOKIE = "staff"
MESSAGES = {
    "invalid": "無效 key",
    "revoked": "key 已撤銷",
    "expired": "key 已過期",
    "locked": "失敗太多次，等 60 秒再試",
}


def _ip(request: HttpRequest) -> str:
    return request.META.get("REMOTE_ADDR", "-")


def _admin_required(view):
    @wraps(view)
    def wrapped(request: HttpRequest, *args, **kwargs):
        username = os.environ.get("ADMIN_USERNAME", "")
        password = os.environ.get("ADMIN_PASSWORD", "")
        header = request.headers.get("Authorization", "")
        try:
            scheme, encoded = header.split(" ", 1)
            supplied = base64.b64decode(encoded, validate=True).decode("utf-8")
            supplied_username, supplied_password = supplied.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            supplied_username = supplied_password = ""
            scheme = ""
        valid = bool(username and password and scheme.lower() == "basic")
        valid = valid and hmac.compare_digest(supplied_username.encode(), username.encode())
        valid = valid and hmac.compare_digest(supplied_password.encode(), password.encode())
        if not valid:
            if _wants_json(request):
                response = JsonResponse({"error": "Admin authentication required"}, status=401)
            else:
                response = HttpResponse("Admin authentication required", status=401)
            response["WWW-Authenticate"] = 'Basic realm="AI Server admin"'
            response["Cache-Control"] = "no-store"
            return response
        response = view(request, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response
    return wrapped


def _read_hash(request: HttpRequest) -> str | None:
    return request.get_signed_cookie(COOKIE, default=None, salt="staff-key")


def _wants_json(request: HttpRequest) -> bool:
    return request.META.get("CONTENT_TYPE", "").startswith("application/json")


def _body(request: HttpRequest) -> dict:
    try:
        data = json.loads(request.body.decode() or "{}")
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _notice(request: HttpRequest) -> str:
    code = request.GET.get("notice", "")
    day = request.GET.get("day", "")
    try:
        shown = date.fromisoformat(day).isoformat() if day else ""
    except ValueError:
        shown = ""
    if code == "scheduled" and shown:
        return f"已記錄離職。{shown} 當日先停用，而家仍然登入到。"
    return {
        "revoked": "已停用。員工再登入會失敗。",
        "scheduled": "已記錄離職。last day 當日先停用，而家仍然登入到。",
        "restored": "已取消離職，key 恢復使用中。",
        "need_day": "tick 咗離職就要填 last day。",
        "bad_date": "last day 格式要 YYYY-MM-DD。",
        "missing": "搵唔到呢條 key。",
        "need_name": "請填員工名。",
        "bad_name": "員工名唔可以有 | 或者換行。",
        "bad_exp": "到期日格式要 YYYY-MM-DD。",
        "invalid": MESSAGES["invalid"],
        "expired": MESSAGES["expired"],
    }.get(code, "")


def _rows():
    rows = STORE.sync()
    today = date.today()
    out = []
    for row in sorted(rows, key=lambda r: int(r["id"]) if str(r["id"]).isdigit() else 0, reverse=True):
        label = "使用中" if row["status"] == "active" else "已停用"
        kind = "ok" if row["status"] == "active" else "stop"
        exp = row["expires_at"]
        if row["status"] == "active" and exp not in ("", "—"):
            try:
                if today > date.fromisoformat(exp):
                    label, kind = "已過期", "stop"
            except ValueError:
                pass
        if kind == "ok" and row["resigned"] == "yes" and row["last_day"] not in ("", "—"):
            label, kind = f"使用中，{row['last_day']} 停用", "wait"
        out.append(
            {
                **row,
                "label": label,
                "kind": kind,
                "hash_prefix": row["key_hash"][:12] + "…",
                "last_value": "" if row["last_day"] in ("", "—") else row["last_day"],
                "exp_label": "永久" if row["expires_at"] in ("", "—") else row["expires_at"],
            }
        )
    return out


def _check(request: HttpRequest, key: str | None = None, key_hash: str | None = None, event: str = "auth_fail"):
    # A correct key still works during the lock. The lock only stops guessing.
    ip = _ip(request)
    now = time.time()
    try:
        if key is not None:
            return STORE.verify(key)
        if not key_hash:
            raise AuthError("invalid")
        return STORE.verify_hash(key_hash)
    except AuthError as exc:
        if LIMIT.blocked(ip, now):
            raise AuthError("locked", exc.staff) from None
        LIMIT.fail(ip, now)
        STORE.audit(event, exc.staff, exc.code)
        raise


def home(request: HttpRequest) -> HttpResponse:
    return render(request, "home.html")


@_admin_required
def admin_page(request: HttpRequest) -> HttpResponse:
    flash = request.get_signed_cookie("flash_key", default=None, salt="flash-key")
    once = None
    if flash:
        try:
            once = json.loads(flash)
        except json.JSONDecodeError:
            once = None
    response = render(
        request,
        "admin.html",
        {"rows": _rows(), "notice": _notice(request), "once": once},
    )
    if flash:
        response.delete_cookie("flash_key")
    return response


@require_POST
@_admin_required
def generate_key(request: HttpRequest) -> HttpResponse:
    if _wants_json(request):
        data = _body(request)
        staff_name = data.get("staff_name", "")
        expires_at = data.get("expires_at")
    else:
        staff_name = request.POST.get("staff_name", "")
        expires_at = request.POST.get("expires_at") or None
    try:
        issued = STORE.issue(staff_name, expires_at)
    except ValueError as exc:
        if _wants_json(request):
            return JsonResponse({"error": str(exc)}, status=400)
        msg = str(exc)
        if "格式" in msg:
            code = "bad_exp"
        elif "唔可以" in msg:
            code = "bad_name"
        else:
            code = "need_name"
        return redirect(f"/admin/?notice={code}")
    if not _wants_json(request):
        response = redirect("admin")
        response.set_signed_cookie(
            "flash_key",
            json.dumps({"key": issued["key"], "staff_name": issued["staff_name"]}, ensure_ascii=False),
            salt="flash-key",
            httponly=True,
            samesite="Lax",
            max_age=120,
        )
        return response
    return JsonResponse(issued)


@require_POST
@_admin_required
def resign(request: HttpRequest) -> HttpResponse:
    if _wants_json(request):
        data = _body(request)
        resigned = data.get("resigned") in (True, "yes", "true", "1", 1)
        key_id = data.get("id")
        last_day = data.get("last_day")
    else:
        resigned = request.POST.get("resigned") == "yes"
        key_id = request.POST.get("id")
        last_day = request.POST.get("last_day")
    try:
        row = STORE.mark(int(key_id), resigned, last_day)
    except (TypeError, ValueError) as exc:
        code = "bad_date" if "格式" in str(exc) else "need_day"
        if _wants_json(request):
            return JsonResponse({"error": str(exc)}, status=400)
        return redirect(f"/admin/?notice={code}")
    except KeyError:
        if _wants_json(request):
            return JsonResponse({"error": "搵唔到呢條 key"}, status=404)
        return redirect("/admin/?notice=missing")
    if _wants_json(request):
        return JsonResponse(
            {
                "ok": True,
                "id": int(row["id"]),
                "staff_name": row["staff_name"],
                "status": row["status"],
                "resigned": row["resigned"] == "yes",
                "last_day": None if row["last_day"] == "—" else row["last_day"],
            }
        )
    if not resigned:
        return redirect("/admin/?notice=restored")
    if row["status"] == "revoked":
        return redirect("/admin/?notice=revoked")
    return redirect(f"/admin/?notice=scheduled&day={row['last_day']}")


@require_http_methods(["GET", "POST"])
def login_view(request: HttpRequest) -> HttpResponse:
    error = MESSAGES.get(request.GET.get("notice", ""), "")
    if request.method == "POST":
        try:
            user = _check(request, key=request.POST.get("key", ""), event="login_fail")
        except AuthError as exc:
            return render(
                request,
                "login.html",
                {"error": MESSAGES.get(exc.code, MESSAGES["invalid"])},
                status=429 if exc.code == "locked" else 401,
            )
        STORE.audit("login_ok", user["staff_name"], "cookie")
        response = redirect("chat")
        response.set_signed_cookie(
            COOKIE,
            hash_key(request.POST.get("key", "").strip()),
            salt="staff-key",
            httponly=True,
            samesite="Lax",
            max_age=60 * 60 * 8,
        )
        return response
    return render(request, "login.html", {"error": error})


def logout_view(request: HttpRequest) -> HttpResponse:
    response = redirect("login")
    response.delete_cookie(COOKIE)
    return response


def _bearer(request: HttpRequest) -> str | None:
    auth = request.headers.get("Authorization", "")
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return None


@require_GET
def chat_page(request: HttpRequest) -> HttpResponse:
    key_hash = _read_hash(request)
    if not key_hash:
        return redirect("login")
    try:
        user = STORE.verify_hash(key_hash)
    except AuthError as exc:
        STORE.audit("login_fail", exc.staff, exc.code)
        response = redirect(f"/login/?notice={exc.code}")
        response.delete_cookie(COOKIE)
        return response
    return render(request, "chat.html", {"user": user})


@never_cache
@require_POST
def ai_chat(request: HttpRequest) -> JsonResponse:
    token = _bearer(request)
    try:
        if token is not None:
            user = _check(request, key=token, event="chat_fail")
            via = "bearer"
        else:
            user = _check(request, key_hash=_read_hash(request), event="chat_fail")
            via = "cookie"
    except AuthError as exc:
        status = 429 if exc.code == "locked" else 401
        return JsonResponse({"error": MESSAGES.get(exc.code, MESSAGES["invalid"])}, status=status)
    q = str(_body(request).get("q") or "").strip()[:500]
    STORE.audit("chat", user["staff_name"], f"via={via}")
    msg = f"你好 {user['staff_name']}，AI server 正常運作"
    if q:
        msg += f"。已授權回覆：{q}"
    return JsonResponse({"msg": msg, "staff_name": user["staff_name"]})
