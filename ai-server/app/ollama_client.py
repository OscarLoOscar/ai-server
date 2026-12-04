from __future__ import annotations

import json

import httpx

from app.config import get_settings
from app.errors import ServiceDown


class OllamaDown(ServiceDown):
    pass


class ToolUnsupported(Exception):
    pass


def _error_text(status: int, body: bytes) -> str:
    text = body.decode("utf-8", "replace").strip()
    if not text:
        return f"Ollama HTTP {status}"
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return text[:300]
    if isinstance(data, dict) and data.get("error"):
        return str(data["error"])[:300]
    return text[:300]


async def list_models() -> list[str]:
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=1.5) as client:
            res = await client.get(f"{settings.ollama_base_url}/api/tags")
            res.raise_for_status()
            data = res.json()
    except Exception as exc:
        raise OllamaDown("Ollama 未就緒，而家答唔到。稍後再試。") from exc
    return [m.get("name", "") for m in data.get("models", []) if m.get("name")]


def model_ready(models: list[str], name: str) -> bool:
    for item in models:
        if item == name or item.startswith(name + ":") or name.startswith(item):
            return True
    return False


async def stream_chat(model: str, messages: list[dict], tools: list[dict] | None = None, think: bool | None = None):
    settings = get_settings()
    payload: dict = {
        "model": model,
        "messages": messages,
        "stream": True,
        "options": {"num_ctx": settings.num_ctx},
    }
    if tools:
        payload["tools"] = tools
    if think is not None:
        payload["think"] = think
    timeout = httpx.Timeout(connect=3.0, read=None, write=30.0, pool=30.0)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream("POST", f"{settings.ollama_base_url}/api/chat", json=payload) as res:
                if res.status_code >= 400:
                    body = await res.aread()
                    text = _error_text(res.status_code, body)
                    if res.status_code == 400 and "tool" in text.lower():
                        raise ToolUnsupported(text)
                    raise OllamaDown(text or "Ollama 拒絕咗請求")
                async for line in res.aiter_lines():
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if data.get("error"):
                        raise OllamaDown(str(data["error"])[:300])
                    msg = data.get("message") or {}
                    yield {
                        "content": msg.get("content") or "",
                        "thinking": msg.get("thinking") or "",
                        "tool_calls": msg.get("tool_calls") or [],
                        "done": bool(data.get("done")),
                    }
    except (OllamaDown, ToolUnsupported):
        raise
    except httpx.HTTPError as exc:
        raise OllamaDown("Ollama 未就緒，而家答唔到。稍後再試。") from exc
