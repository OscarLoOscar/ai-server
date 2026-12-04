from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent

JWT_TTL = 36000


def _load_dotenv() -> None:
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def _path(name: str, default: Path) -> Path:
    raw = os.environ.get(name, "").strip()
    return Path(raw) if raw else default


def _json_store_path(name: str, default: Path) -> Path:
    # 兼容舊版 .md 路徑（例如 .env 可能仲寫住 keys.md / audit.md），自動轉 .json
    path = _path(name, default)
    return path.with_suffix(".json") if path.suffix == ".md" else path


def _flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes"}


@dataclass(frozen=True)
class Settings:
    jwt_secret: str
    keys_path: Path
    audit_path: Path
    database_url: str
    ollama_base_url: str
    llm_model: str
    reasoning_model: str
    embed_model: str
    num_ctx: int
    chroma_path: Path
    chroma_host: str
    chroma_port: int
    docs_dir: Path
    sql_path: Path
    top_k: int
    rag_score_threshold: float
    hybrid_enabled: bool
    bm25_top_k: int
    rrf_k: int
    fast_tool: bool
    tool_timeout: int
    tool_model: str
    rerank_model: str
    rerank_enabled: bool
    agent_mode: str
    llama_cloud_api_key: str
    cookie_secure: bool
    trust_proxy: bool


@lru_cache
def get_settings() -> Settings:
    _load_dotenv()
    jwt_secret = os.environ.get("JWT_SECRET", "").strip()
    if len(jwt_secret) < 32 or "replace-me" in jwt_secret.lower():
        raise ValueError("Set JWT_SECRET to a random value of at least 32 characters.")
    return Settings(
        jwt_secret=jwt_secret,
        keys_path=_json_store_path("KEYS_PATH", REPO / "data" / "keys.json"),
        audit_path=_json_store_path("AUDIT_PATH", REPO / "data" / "audit.json"),
        database_url=os.environ.get("DATABASE_URL", f"sqlite:///{ROOT / 'data' / 'app.db'}"),
        ollama_base_url=os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/"),
        llm_model=os.environ.get("LLM_MODEL", "qwen3:32b"),
        reasoning_model=os.environ.get("REASONING_MODEL", "qwq:32b"),
        embed_model=os.environ.get("EMBED_MODEL", "bge-m3"),
        num_ctx=int(os.environ.get("OLLAMA_NUM_CTX", "8192")),
        chroma_path=_path("CHROMA_PATH", ROOT / "data" / "chroma"),
        chroma_host=os.environ.get("CHROMA_HOST", "").strip(),
        chroma_port=int(os.environ.get("CHROMA_PORT", "8000")),
        docs_dir=_path("DOCS_DIR", ROOT / "data" / "docs"),
        sql_path=_path("SQL_DATABASE_PATH", ROOT / "data" / "company.sqlite"),
        top_k=int(os.environ.get("TOP_K", "4")),
        rag_score_threshold=float(os.environ.get("RAG_SCORE_THRESHOLD", "0.6")),
        hybrid_enabled=os.environ.get("HYBRID_ENABLED", "1").strip().lower() in {"1", "true", "yes"},
        bm25_top_k=int(os.environ.get("BM25_TOP_K", "4")),
        rrf_k=int(os.environ.get("RRF_K", "60")),
        fast_tool=os.environ.get("FAST_TOOL", "1").strip().lower() in {"1", "true", "yes"},
        tool_timeout=int(os.environ.get("TOOL_TIMEOUT", "45")),
        tool_model=os.environ.get("TOOL_MODEL", "").strip(),
        rerank_model=os.environ.get("RERANK_MODEL", "BAAI/bge-reranker-v2-m3"),
        rerank_enabled=os.environ.get("RERANK_ENABLED", "0").strip().lower() in {"1", "true", "yes"},
        agent_mode=os.environ.get("AGENT_MODE", "function").strip().lower() or "function",
        llama_cloud_api_key=os.environ.get("LLAMA_CLOUD_API_KEY", "").strip(),
        cookie_secure=_flag("COOKIE_SECURE", default=True),
        trust_proxy=_flag("TRUST_PROXY"),
    )
