"""LlamaIndex RAG + SQL tools. Ollama streams the answer. Same bge-m3 for index and query."""
from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

from sqlalchemy import create_engine, event, text

from app.config import get_settings
from app.errors import ServiceDown
from app.ollama_client import ToolUnsupported, stream_chat
from app.rag.samples import ensure_samples

log = logging.getLogger("ai-server.rag")

_CACHE: dict[tuple, tuple[float, str]] = {}
_CACHE_LOCK = Lock()
_CACHE_TTL = 300.0
_CACHE_MAX = 256
_SQL_PROMPT = None
_TEXT_EXTS = {".docx", ".txt", ".md"}
_EXCEL_FRAME = None
_EXCEL_FRAME_FP = None
_EXCEL_FRAME_LOCK = Lock()
_INGEST_LOCK = Lock()
_MANIFEST_VERSION = 1
_BM25_CACHE: dict = {}
_BM25_LOCK = Lock()
_TOOL_CACHE: dict[tuple, tuple[float, tuple[str, list]]] = {}
_TOOL_CACHE_LOCK = Lock()
_TOOL_CACHE_TTL = 300.0
_TOOL_CACHE_MAX = 128
_STARTED = time.time()
_LAST_INGEST: dict = {}

CITATION_RULE = (
    "用繁體中文回答。"
    "如果有【資料】，只可以根據資料答，唔好作數。"
    "資料唔夠就講唔知道。"
    "唔好把 key、token、密碼寫出嚟。"
)

_GREET = {"hi", "hello", "hey", "你好", "哈囉", "早晨", "嗨", "早", "早晨呀"}
_SQL = ("幾多", "總數", "平均", "合計", "名單", "邊個", "how many", "count", "sum", "average", "select ", "部門", "銷售")
_EXCEL = ("excel", "xlsx", "試算", "表格", "spreadsheet", "銷售表")
_POLICY_WORDS = ("年假", "病假", "報銷", "手冊", "假期", "政策", "試用期", "辦公時間")
_FAST_SQL_WORDS = (
    "員工", "部門", "職位", "名單", "人事", "工程部", "銷售部",
    "staff", "department", "headcount", "sales", "金額", "產品", "區域",
)
_FAST_EXCEL_WORDS = ("excel", "xlsx", "試算表", "spreadsheet", "銷售表")
# 已移除 keyword 閘門：改用 bge-m3 語義向量 + 分數門檻（rag_score_threshold）做跨語言檢索。
_STATUS = {
    "search_docs": "正在查文件",
    "query_sql": "正在查 SQL",
    "query_excel": "正在查表格",
}


def should_retrieve(message: str) -> bool:
    text = message.strip().lower()
    if text in _GREET:
        return False
    return len(text) >= 2


def wants_sql(message: str) -> bool:
    text = message.lower()
    return any(word in text for word in _SQL)


def wants_excel(message: str) -> bool:
    text = message.lower()
    return any(word in text for word in _EXCEL)


def _fast_tool(message: str, enabled: list[str]) -> str | None:
    text = message.lower()
    if any(word in text for word in _POLICY_WORDS):
        return None
    if "excel" in enabled and any(word in text for word in _FAST_EXCEL_WORDS):
        return "query_excel"
    if "sql" in enabled and any(word in text for word in _FAST_SQL_WORDS):
        return "query_sql"
    return None


def _normalize_query(text: str) -> str:
    return re.sub(r"[\s，。！？、,.!?;；:：]+", " ", (text or "").strip().lower()).strip()


def _tool_cache_get(key: tuple):
    now = time.monotonic()
    with _TOOL_CACHE_LOCK:
        item = _TOOL_CACHE.get(key)
        if item is None:
            return None
        stamp, value = item
        if now - stamp > _TOOL_CACHE_TTL:
            _TOOL_CACHE.pop(key, None)
            return None
        return value


def _tool_cache_set(key: tuple, value: tuple[str, list]) -> None:
    now = time.monotonic()
    with _TOOL_CACHE_LOCK:
        if len(_TOOL_CACHE) >= _TOOL_CACHE_MAX:
            for stale in [k for k, (stamp, _) in _TOOL_CACHE.items() if now - stamp > _TOOL_CACHE_TTL]:
                _TOOL_CACHE.pop(stale, None)
            if len(_TOOL_CACHE) >= _TOOL_CACHE_MAX:
                _TOOL_CACHE.pop(next(iter(_TOOL_CACHE)), None)
        _TOOL_CACHE[key] = (now, value)


def _cache_get(key: tuple):
    now = time.monotonic()
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item is None:
            return None
        stamp, value = item
        if now - stamp > _CACHE_TTL:
            _CACHE.pop(key, None)
            return None
        return value


def _cache_set(key: tuple, value: str) -> None:
    now = time.monotonic()
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            for stale in [k for k, (stamp, _) in _CACHE.items() if now - stamp > _CACHE_TTL]:
                _CACHE.pop(stale, None)
            if len(_CACHE) >= _CACHE_MAX:
                _CACHE.pop(next(iter(_CACHE)), None)
        _CACHE[key] = (now, value)


def _sql_prompt():
    global _SQL_PROMPT
    if _SQL_PROMPT is None:
        from llama_index.core.prompts import PromptTemplate
        from llama_index.core.prompts.default_prompts import DEFAULT_TEXT_TO_SQL_PROMPT

        template = DEFAULT_TEXT_TO_SQL_PROMPT.template
        hint = (
            "\nFor Chinese department names, use LIKE with the short form: 工程, 銷售, 人事. "
            "For example, 人事部 should match department LIKE '%人事%'."
        )
        if "{schema}" in template:
            template = template.replace("{schema}", "{schema}" + hint, 1)
        _SQL_PROMPT = PromptTemplate(template)
    return _SQL_PROMPT


def _file_stamp(path: Path) -> tuple:
    try:
        stat = path.stat()
        return (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (str(path), 0, 0)


def format_context(sources: list[dict], notes: list[str]) -> str:
    parts = []
    for src in sources:
        text = src.get("content") or src.get("snippet") or ""
        parts.append(f"[來源 {src.get('file') or 'unknown'}]\n{text}")
    for note in notes:
        if note:
            parts.append(note)
    return "\n\n".join(parts)


def _merge(old: list[dict], new: list[dict]) -> None:
    seen = {(item.get("file"), item.get("snippet")) for item in old}
    for item in new:
        key = (item.get("file"), item.get("snippet"))
        if key in seen:
            continue
        seen.add(key)
        old.append(item)


def ro_engine(path: Path):
    engine = create_engine(f"sqlite:///{path.resolve()}", connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _readonly(dbapi, _record):
        cur = dbapi.cursor()
        cur.execute("PRAGMA query_only = ON")
        cur.close()

    return engine


def _marker() -> Path:
    return get_settings().chroma_path / "embed_model.txt"


def check_embed(write: bool) -> None:
    settings = get_settings()
    marker = _marker()
    if marker.exists():
        current = marker.read_text(encoding="utf-8").strip()
        if current and current != settings.embed_model:
            raise ServiceDown(
                f"索引用咗 {current}，而家係 {settings.embed_model}。請刪除 data/chroma 再索引。"
            )
    elif write:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(settings.embed_model, encoding="utf-8")


def _embedder():
    from llama_index.embeddings.ollama import OllamaEmbedding

    settings = get_settings()
    params = inspect.signature(OllamaEmbedding.__init__).parameters
    kwargs: dict = {}
    if "model_name" in params:
        kwargs["model_name"] = settings.embed_model
    else:
        kwargs["model"] = settings.embed_model
    if "base_url" in params:
        kwargs["base_url"] = settings.ollama_base_url
    elif "api_base" in params:
        kwargs["api_base"] = settings.ollama_base_url
    if "request_timeout" in params:
        kwargs["request_timeout"] = 8.0
    elif "client_kwargs" in params:
        kwargs["client_kwargs"] = {"timeout": 8.0}
    try:
        return OllamaEmbedding(**kwargs)
    except TypeError:
        kwargs.pop("model_name", None)
        kwargs["model"] = settings.embed_model
        return OllamaEmbedding(**kwargs)


def _li_llm(model: str, tool: bool = False):
    from llama_index.llms.ollama import Ollama

    settings = get_settings()
    params = inspect.signature(Ollama.__init__).parameters
    kwargs: dict = {"model": model, "request_timeout": 180.0}
    if "base_url" in params:
        kwargs["base_url"] = settings.ollama_base_url
    elif "api_base" in params:
        kwargs["api_base"] = settings.ollama_base_url
    if "context_window" in params:
        kwargs["context_window"] = settings.num_ctx
    if "additional_kwargs" in params:
        extra: dict = {"think": False}
        if tool:
            extra.update({"temperature": 0.0, "num_predict": 512})
        kwargs["additional_kwargs"] = extra
    return Ollama(**kwargs)


def _configure_llama() -> None:
    from llama_index.core import Settings

    settings = get_settings()
    Settings.embed_model = _embedder()
    Settings.llm = _li_llm(settings.llm_model)


def _chroma_client():
    import chromadb

    settings = get_settings()
    if settings.chroma_host:
        return chromadb.HttpClient(host=settings.chroma_host, port=settings.chroma_port)
    settings.chroma_path.mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(path=str(settings.chroma_path))


def _collection():
    client = _chroma_client()
    try:
        return client.get_collection("company")
    except Exception:
        return client.get_or_create_collection("company", metadata={"hnsw:space": "cosine"})


def vector_status() -> tuple[str, str]:
    try:
        _collection().count()
        return "ok", ""
    except Exception as exc:
        return "down", str(exc)[:200]


def _tokens(text: str) -> list[str]:
    text = (text or "").lower()
    latin = re.findall(r"[a-z0-9][a-z0-9_-]*", text)
    cjk = "".join(re.findall(r"[㐀-鿿]", text))
    grams = [cjk[i : i + 2] for i in range(max(0, len(cjk) - 1))]
    return latin + grams


def _matches_filters(meta: dict, filters: dict | None) -> bool:
    if not filters:
        return True
    return all(meta.get(key) == value for key, value in filters.items())


def _manifest_stamp(settings) -> int:
    try:
        return _manifest_path(settings).stat().st_mtime_ns
    except OSError:
        return 0


def _bm25_index(col):
    settings = get_settings()
    key = (
        settings.chroma_host,
        str(settings.chroma_path),
        col.count(),
        _manifest_stamp(settings),
    )
    with _BM25_LOCK:
        if _BM25_CACHE.get("key") == key:
            return _BM25_CACHE["value"]
        from rank_bm25 import BM25Okapi

        raw = col.get(include=["documents", "metadatas"])
        docs = raw.get("documents") or []
        metas = raw.get("metadatas") or []
        corpus = [_tokens(doc or "") for doc in docs]
        value = (BM25Okapi(corpus), docs, metas) if corpus else (None, [], [])
        _BM25_CACHE.clear()
        _BM25_CACHE.update({"key": key, "value": value})
        return value


def _bm25_candidates(query: str, top_k: int, filters: dict | None = None) -> list[dict]:
    try:
        bm25, docs, metas = _bm25_index(_collection())
    except Exception:
        log.warning("BM25 index unavailable", exc_info=True)
        return []
    if bm25 is None:
        return []
    scores = bm25.get_scores(_tokens(query))
    order = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
    out = []
    for idx in order:
        score = float(scores[idx])
        if score <= 0:
            break
        meta = metas[idx] or {}
        if not _matches_filters(meta, filters):
            continue
        content = (docs[idx] or "").strip()
        snippet = content.replace("\n", " ")
        if len(snippet) > 400:
            snippet = snippet[:400] + "…"
        file_name = Path(str(meta.get("file_name") or meta.get("file_path") or "unknown")).name
        out.append(
            {
                "file": file_name,
                "snippet": snippet,
                "content": content,
                "score": score,
                "bm25_score": score,
            }
        )
        if len(out) >= top_k:
            break
    return out


def _merge_hybrid(vector: list[dict], bm25: list[dict], top_k: int, rrf_k: int) -> list[dict]:
    merged: dict[tuple, dict] = {}
    for rank, item in enumerate(vector):
        key = (item.get("file"), (item.get("content") or item.get("snippet") or "")[:200])
        entry = dict(item)
        entry["_rrf"] = 1.0 / (rrf_k + rank + 1)
        merged[key] = entry
    for rank, item in enumerate(bm25):
        key = (item.get("file"), (item.get("content") or item.get("snippet") or "")[:200])
        weight = 1.0 / (rrf_k + rank + 1)
        if key in merged:
            merged[key]["_rrf"] += weight
            merged[key]["bm25_score"] = item.get("bm25_score")
        else:
            entry = dict(item)
            entry["_rrf"] = weight
            merged[key] = entry
    ranked = sorted(merged.values(), key=lambda item: item["_rrf"], reverse=True)
    return ranked[:top_k]


def retrieve(query: str, filters: dict | None = None) -> list[dict]:
    settings = get_settings()
    try:
        check_embed(write=False)
        _configure_llama()
        col = _collection()
        if col.count() == 0:
            return []
        from llama_index.core import VectorStoreIndex
        from llama_index.vector_stores.chroma import ChromaVectorStore

        index = VectorStoreIndex.from_vector_store(ChromaVectorStore(chroma_collection=col))
        # 檢索多啲 candidate 俾 reranker / hybrid merge
        fetch_k = max(settings.top_k * 3, settings.top_k)
        kwargs = {"similarity_top_k": fetch_k}
        if filters:
            from llama_index.core.vector_stores import MetadataFilter, MetadataFilters

            kwargs["filters"] = MetadataFilters(
                filters=[MetadataFilter(key=key, value=value) for key, value in filters.items()]
            )
        nodes = index.as_retriever(**kwargs).retrieve(query)
    except ServiceDown:
        raise
    except Exception as exc:
        raise ServiceDown(f"向量庫未就緒：{exc}") from exc
    threshold = settings.rag_score_threshold
    candidates = []
    for item in nodes:
        score = float(item.score or 0)
        if score < threshold:
            continue
        node = item.node
        meta = node.metadata or {}
        file_name = Path(str(meta.get("file_name") or meta.get("file_path") or "unknown")).name
        content = (node.get_content() or "").strip()
        snippet = content.replace("\n", " ")
        if len(snippet) > 400:
            snippet = snippet[:400] + "…"
        candidates.append(
            {
                "file": file_name,
                "snippet": snippet,
                "content": content,
                "score": score,
                "vector_score": score,
            }
        )
    if settings.hybrid_enabled:
        bm25 = _bm25_candidates(query, settings.bm25_top_k, filters)
        if bm25:
            candidates = _merge_hybrid(candidates, bm25, fetch_k, settings.rrf_k)
    # cross-lingual rerank（啟用時）
    if settings.rerank_enabled and len(candidates) > 1:
        from app.rag.reranker import rerank

        candidates = rerank(query, candidates, settings.rerank_model)
    out = []
    for c in candidates[: settings.top_k]:
        item = {
            "file": c["file"],
            "snippet": c["snippet"],
            "content": c.get("content") or c["snippet"],
            "score": c.get("rerank_score", c.get("score", c.get("_rrf", 0))),
        }
        if c.get("vector_score") is not None:
            item["vector_score"] = c["vector_score"]
        if c.get("bm25_score") is not None:
            item["bm25_score"] = c["bm25_score"]
        out.append(item)
    return out


def _pdf_files(docs_dir: Path) -> tuple[list[Path], list[Path]]:
    scanned_dir = docs_dir / "scanned"
    normal: list[Path] = []
    scanned: list[Path] = []
    for path in sorted(docs_dir.rglob("*.pdf")):
        if not path.is_file():
            continue
        if scanned_dir.exists() and path.is_relative_to(scanned_dir):
            scanned.append(path)
        else:
            normal.append(path)
    return normal, scanned


def _load_pdfs(
    docs_dir: Path,
    normal_files: list[Path] | None = None,
    scanned_files: list[Path] | None = None,
) -> tuple[list, list[str]]:
    from llama_index.core import SimpleDirectoryReader

    warnings: list[str] = []
    docs: list = []
    all_normal, all_scanned = _pdf_files(docs_dir)
    normal = all_normal if normal_files is None else normal_files
    scanned = all_scanned if scanned_files is None else scanned_files
    if scanned:
        key = get_settings().llama_cloud_api_key
        parsed = False
        if key:
            try:
                try:
                    from llama_parse import LlamaParse
                except ImportError:
                    from llama_cloud_services import LlamaParse
                parser = LlamaParse(api_key=key, result_type="markdown")
                for path in scanned:
                    parsed_docs = parser.load_data(str(path))
                    for doc in parsed_docs:
                        meta = dict(doc.metadata or {})
                        meta.setdefault("file_name", path.name)
                        meta.setdefault("file_path", str(path))
                        doc.metadata = meta
                    docs.extend(parsed_docs)
                parsed = True
            except Exception as exc:
                warnings.append(f"LlamaParse 失敗，掃描 PDF 改用 pypdf：{exc}")
        if not parsed:
            if not key:
                warnings.append("未設定 LLAMA_CLOUD_API_KEY，掃描 PDF 用 pypdf，複雜掃描件可能抽唔到字。")
            docs.extend(SimpleDirectoryReader(input_files=[str(path) for path in scanned]).load_data())
    if normal:
        docs.extend(SimpleDirectoryReader(input_files=[str(path) for path in normal]).load_data())
    return docs, warnings


def _text_files(docs_dir: Path) -> list[Path]:
    return sorted(
        path
        for path in docs_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in _TEXT_EXTS
    )


def _load_text_docs(docs_dir: Path, warnings: list[str], files: list[Path] | None = None) -> list:
    files = _text_files(docs_dir) if files is None else files
    if not files:
        return []
    from llama_index.core import SimpleDirectoryReader

    try:
        return SimpleDirectoryReader(input_files=[str(path) for path in files]).load_data()
    except Exception as exc:
        warnings.append(f"文字檔批量讀取失敗，改為逐個檔案讀：{exc}")
        docs: list = []
        for path in files:
            try:
                docs.extend(SimpleDirectoryReader(input_files=[str(path)]).load_data())
            except Exception as item_exc:
                warnings.append(f"{path.name}: {item_exc}")
        return docs


def _excel_files(docs_dir: Path) -> list[Path]:
    return sorted(path for path in docs_dir.rglob("*.xlsx") if path.is_file())


def _dedupe_columns(frame):
    seen: dict[str, int] = {}
    columns = []
    for column in frame.columns:
        name = str(column)
        seen[name] = seen.get(name, 0) + 1
        columns.append(name if seen[name] == 1 else f"{name}_{seen[name]}")
    out = frame.copy()
    out.columns = columns
    return out


def _read_excels(docs_dir: Path, files: list[Path] | None = None) -> tuple[list, object, list[str]]:
    """Read every XLSX once; return docs, a combined DataFrame, and warnings."""
    import pandas as pd
    from llama_index.core import Document

    docs: list = []
    frames: list = []
    warnings: list[str] = []
    for path in (_excel_files(docs_dir) if files is None else files):
        try:
            book = pd.read_excel(path, sheet_name=None)
        except Exception as exc:
            warnings.append(f"{path.name}: {exc}")
            continue
        for sheet, frame in book.items():
            frame = frame.copy()
            if "來源" in frame.columns:
                frame = frame.rename(columns={"來源": "原始來源"})
            frame = _dedupe_columns(frame)
            source_path = str(path.relative_to(docs_dir))
            source = f"{source_path}:{sheet}"
            frame.insert(0, "來源", source)
            frames.append(frame)
            docs.append(
                Document(
                    text=frame.to_csv(index=False),
                    metadata={
                        "file_name": path.name,
                        "file_path": str(path),
                        "sheet": sheet,
                        "source": source,
                        "source_path": source_path,
                    },
                )
            )
    combined = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    return docs, combined, warnings


def _load_excels(docs_dir: Path) -> list:
    docs, _frame, _warnings = _read_excels(docs_dir)
    return docs


def _excel_fingerprint(files: list[Path]) -> tuple:
    out = []
    for path in files:
        try:
            stat = path.stat()
        except OSError:
            continue
        out.append((str(path.resolve()), stat.st_mtime_ns, stat.st_size))
    return tuple(out)


def _excel_cache_path(settings) -> Path:
    return settings.docs_dir.parent / "excel_cache.sqlite"


def _write_excel_cache(frame, fingerprint: tuple) -> None:
    import pandas as pd

    path = _excel_cache_path(get_settings())
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if frame is None or frame.empty:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        conn = sqlite3.connect(str(tmp))
        try:
            frame.to_sql("excel_rows", conn, if_exists="replace", index=False)
            meta = pd.DataFrame(
                [
                    {
                        "fingerprint": json.dumps(fingerprint, ensure_ascii=False),
                        "rows": int(len(frame)),
                    }
                ]
            )
            meta.to_sql("_cache_meta", conn, if_exists="replace", index=False)
        finally:
            conn.close()
        os.replace(tmp, path)
    except Exception:
        log.exception("excel cache write failed")
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass


def _read_excel_cache(fingerprint: tuple):
    import pandas as pd

    path = _excel_cache_path(get_settings())
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(str(path))
        try:
            meta = pd.read_sql_query("SELECT fingerprint FROM _cache_meta LIMIT 1", conn)
            if meta.empty:
                return None
            if str(meta.iloc[0]["fingerprint"]) != json.dumps(fingerprint, ensure_ascii=False):
                return None
            return pd.read_sql_query("SELECT * FROM excel_rows", conn)
        finally:
            conn.close()
    except Exception:
        log.warning("excel cache read failed", exc_info=True)
        return None


def _excel_frame(force: bool = False):
    """Shared Excel DataFrame. Read SQLite cache first; build once if stale."""
    global _EXCEL_FRAME, _EXCEL_FRAME_FP
    settings = get_settings()
    files = _excel_files(settings.docs_dir)
    fingerprint = _excel_fingerprint(files)
    with _EXCEL_FRAME_LOCK:
        if not force and _EXCEL_FRAME is not None and _EXCEL_FRAME_FP == fingerprint:
            return _EXCEL_FRAME
        frame = _read_excel_cache(fingerprint)
        if frame is None:
            _docs, frame, _warnings = _read_excels(settings.docs_dir)
            _write_excel_cache(frame, fingerprint)
        _EXCEL_FRAME = frame
        _EXCEL_FRAME_FP = fingerprint
        return frame


def _ingest_files(docs_dir: Path) -> list[tuple[str, Path]]:
    normal, scanned = _pdf_files(docs_dir)
    items = [("pdf", path) for path in normal]
    items.extend(("pdf_scanned", path) for path in scanned)
    items.extend(("text", path) for path in _text_files(docs_dir))
    items.extend(("excel", path) for path in _excel_files(docs_dir))
    return items


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_records(docs_dir: Path, old: dict[str, dict] | None = None) -> dict[str, dict]:
    old = old or {}
    records: dict[str, dict] = {}
    for kind, path in _ingest_files(docs_dir):
        rel = str(path.relative_to(docs_dir))
        stat = path.stat()
        previous = old.get(rel) or {}
        if (
            previous.get("hash")
            and previous.get("size") == stat.st_size
            and previous.get("mtime_ns") == stat.st_mtime_ns
        ):
            digest = previous["hash"]
        else:
            digest = _file_hash(path)
        records[rel] = {
            "hash": digest,
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "kind": kind,
        }
    return records


def _manifest_path(settings) -> Path:
    return settings.docs_dir.parent / "ingest_manifest.json"


def _load_manifest(path: Path):
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("version") != _MANIFEST_VERSION:
        return None
    files = data.get("files")
    if not isinstance(files, dict) or not all(isinstance(item, dict) for item in files.values()):
        return None
    return data


def _save_manifest(
    path: Path,
    embed_model: str,
    records: dict[str, dict],
    embeddings: int,
    docs_dir: Path,
) -> None:
    payload = {
        "version": _MANIFEST_VERSION,
        "embed_model": embed_model,
        "docs_dir": str(docs_dir.resolve()),
        "files": records,
        "embeddings": embeddings,
        "updated_at": int(time.time()),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _diff_records(old: dict[str, dict], current: dict[str, dict]) -> tuple[list[str], list[str], list[str]]:
    old_names = set(old)
    current_names = set(current)
    added = sorted(current_names - old_names)
    removed = sorted(old_names - current_names)
    changed = sorted(
        rel
        for rel in (old_names & current_names)
        if old[rel].get("hash") != current[rel].get("hash")
    )
    return added, changed, removed


def _normalize_source_metadata(docs: list, docs_dir: Path) -> None:
    root = docs_dir.resolve()
    for doc in docs:
        meta = dict(doc.metadata or {})
        raw = meta.get("file_path") or meta.get("file_name")
        if raw:
            try:
                meta["source_path"] = str(Path(str(raw)).resolve().relative_to(root))
            except (OSError, ValueError):
                meta.setdefault("source_path", str(raw))
        doc.metadata = meta


def _delete_sources(col, rels: list[str]) -> None:
    if not rels:
        return
    try:
        col.delete(where={"source_path": {"$in": list(rels)}})
        return
    except Exception:
        log.warning("batch delete failed; deleting one by one", exc_info=True)
    for rel in rels:
        try:
            col.delete(where={"source_path": rel})
        except Exception:
            log.warning("failed to delete %s", rel, exc_info=True)


def _sql_table_names() -> list[str]:
    ensure_samples()
    import sqlite3

    with sqlite3.connect(get_settings().sql_path) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    return [row[0] for row in rows]


def _parse_sql_response(raw: str) -> str:
    response = (raw or "").strip()
    sql_result_start = response.find("SQLResult:")
    if sql_result_start != -1:
        response = response[:sql_result_start]
    sql_query_start = response.find("SQLQuery:")
    if sql_query_start != -1:
        response = response[sql_query_start:].replace("SQLQuery:", "")
    response = response.replace("```sql", "").replace("```", "").strip()
    semi = response.find(";")
    if semi != -1:
        response = response[: semi + 1]
    return response.strip()


def query_sql(question: str, model: str | None = None) -> str:
    ensure_samples()
    settings = get_settings()
    model_name = model or settings.llm_model
    key = ("sql", model_name, question, _file_stamp(settings.sql_path))
    cached = _cache_get(key)
    if cached is not None:
        return cached
    from llama_index.core import SQLDatabase

    tables = ["staff", "sales"]
    engine = ro_engine(settings.sql_path)
    db = SQLDatabase(engine, include_tables=tables, sample_rows_in_table_info=1)
    schema = "\n\n".join(db.get_single_table_info(name) for name in tables)
    prompt = _sql_prompt().format(dialect="sqlite", schema=schema, query_str=question)
    raw = str(_li_llm(model_name, tool=True).complete(prompt))
    sql = _parse_sql_response(raw)
    if not sql.lower().startswith(("select", "with")):
        raise ServiceDown(f"SQL 生成失敗：{sql[:160] or 'empty'}")
    with engine.connect() as conn:
        cursor = conn.execute(text(sql))
        if cursor.returns_rows:
            rows = cursor.fetchall()
            result = str([tuple(row) for row in rows])
        else:
            result = "(no rows)"
    reply = f"SQL: {sql}\nResult: {result}"
    _cache_set(key, reply)
    return reply


def _pandas_query_engine():
    """Import PandasQueryEngine without llama_index.experimental's broken package init."""
    import sys
    import types
    from pathlib import Path

    import llama_index.core

    root = Path(llama_index.core.__file__).resolve().parents[1] / "experimental"
    if not root.exists():
        raise ImportError("llama-index-experimental is not installed")

    def stub(name: str, path: Path) -> None:
        if name in sys.modules:
            return
        mod = types.ModuleType(name)
        mod.__path__ = [str(path)]
        mod.__package__ = name
        sys.modules[name] = mod

    stub("llama_index.experimental", root)
    stub("llama_index.experimental.query_engine", root / "query_engine")
    stub("llama_index.experimental.query_engine.pandas", root / "query_engine" / "pandas")
    from llama_index.experimental.query_engine.pandas.pandas_query_engine import PandasQueryEngine

    # PandasQueryEngine 用 signal.SIGALRM 做 30 秒 timeout，但 signal 只可以喺
    # main thread 用；tool 係經 asyncio.to_thread 行，所以一定要換走個 timeout，
    # 否則會出 "signal only works in main thread"。本地 demo 資料細，LLM 本身亦有
    # request timeout；如果要硬性隔離，應該將成個查詢丟去 subprocess 行。
    import llama_index.experimental.exec_utils as exec_utils
    from contextlib import contextmanager

    if not getattr(exec_utils, "_ai_server_signal_patched", False):

        @contextmanager
        def _no_signal_timeout(_seconds):
            yield

        exec_utils._time_limit = _no_signal_timeout
        exec_utils._ai_server_signal_patched = True

    return PandasQueryEngine


def query_excel(question: str, model: str | None = None) -> str:
    _configure_llama()
    settings = get_settings()
    model_name = model or settings.llm_model
    files = _excel_files(settings.docs_dir)
    fingerprint = _excel_fingerprint(files)
    key = ("excel", model_name, question, fingerprint)
    cached = _cache_get(key)
    if cached is not None:
        return cached
    frame = _excel_frame()
    if frame is None or frame.empty:
        return "未有 Excel 檔。"
    engine_cls = _pandas_query_engine()
    qe = engine_cls(df=frame, llm=_li_llm(model_name, tool=True), verbose=False)
    text = str(qe.query(question))
    _cache_set(key, text)
    return text


def _search_docs_fn(query: str) -> str:
    return format_context(retrieve(query), []) or "無匹配文件"


def _sql_fn(query: str, model: str | None = None) -> str:
    return query_sql(query, model)


def _excel_fn(query: str, model: str | None = None) -> str:
    return query_excel(query, model)


def _li_function_tools(enabled: list[str], model: str | None = None):
    from llama_index.core.tools import FunctionTool

    tools = []
    if "rag" in enabled:
        tools.append(
            FunctionTool.from_defaults(
                fn=_search_docs_fn,
                name="search_docs",
                description="Search company PDFs / handbook for policies, annual leave, sick leave, and reimbursement.",
            )
        )
    if "sql" in enabled:
        def _sql_tool(query: str) -> str:
            return _sql_fn(query, model)

        tools.append(
            FunctionTool.from_defaults(
                fn=_sql_tool,
                name="query_sql",
                description=(
                    "Read-only SQL over staff (name, department, title) and sales "
                    "(product, month, amount, region). Use for any staff / department / "
                    "headcount / sales question BEFORE answering. Department values use "
                    "short forms: 工程, 銷售, 人事."
                ),
            )
        )
    if "excel" in enabled:
        def _excel_tool(query: str) -> str:
            return _excel_fn(query, model)

        tools.append(
            FunctionTool.from_defaults(
                fn=_excel_tool,
                name="query_excel",
                description="Query sales.xlsx for product / month / amount / region questions. Use before answering sales questions.",
            )
        )
    return tools


def _make_agent(mode: str, tools, llm, system_prompt: str):
    if mode == "react":
        try:
            from llama_index.core.agent.workflow import ReActAgent

            return ReActAgent(tools=tools, llm=llm, system_prompt=system_prompt)
        except (ImportError, TypeError):
            from llama_index.core.agent import ReActAgent

            if hasattr(ReActAgent, "from_tools"):
                return ReActAgent.from_tools(tools, llm=llm, system_prompt=system_prompt, verbose=False)
            return ReActAgent(tools=tools, llm=llm, system_prompt=system_prompt, verbose=False)
    try:
        from llama_index.core.agent.workflow import FunctionAgent

        return FunctionAgent(tools=tools, llm=llm, system_prompt=system_prompt)
    except (ImportError, TypeError):
        from llama_index.core.agent import FunctionCallingAgent

        if hasattr(FunctionCallingAgent, "from_tools"):
            return FunctionCallingAgent.from_tools(tools, llm=llm, system_prompt=system_prompt, verbose=False)
        return FunctionCallingAgent(tools=tools, llm=llm, system_prompt=system_prompt, verbose=False)


def build_agent(mode: str, model: str, system_prompt: str = "", tools: list[str] | None = None):
    enabled = tools or ["rag", "excel", "sql"]
    return _make_agent(mode, _li_function_tools(enabled, model), _li_llm(model), system_prompt or "你係公司助手")


@contextmanager
def _ingest_file_lock(path: Path):
    try:
        import fcntl
    except ImportError:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]
    handle = open(f"/tmp/ai-server-ingest-{digest}.lock", "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def _ingest_guard(func):
    @functools.wraps(func)
    def wrapped(*args, **kwargs):
        settings = get_settings()
        with _ingest_file_lock(_manifest_path(settings)):
            return func(*args, **kwargs)

    return wrapped


@_ingest_guard
def ingest(force: bool = False) -> dict:
    global _EXCEL_FRAME, _EXCEL_FRAME_FP
    with _INGEST_LOCK:
        settings = get_settings()
        ensure_samples()
        try:
            _configure_llama()
        except Exception as exc:
            raise ServiceDown(f"LlamaIndex 未就緒：{exc}") from exc
        check_embed(write=True)
        docs_dir = settings.docs_dir
        manifest_path = _manifest_path(settings)
        old = _load_manifest(manifest_path)
        old_files = (
            old.get("files", {})
            if old and old.get("docs_dir") == str(docs_dir.resolve())
            else {}
        )
        current = _file_records(docs_dir, old_files)

        client = _chroma_client()
        col = client.get_or_create_collection("company", metadata={"hnsw:space": "cosine"})
        expected = int(old.get("embeddings", 0)) if old else 0
        full = bool(
            force
            or old is None
            or old.get("embed_model") != settings.embed_model
            or old.get("docs_dir") != str(docs_dir.resolve())
            or (current and col.count() == 0)
            or (expected and col.count() != expected)
        )

        warnings: list[str] = []
        docs: list = []
        mode = "full"
        added: list[str] = []
        changed: list[str] = []
        removed: list[str] = []
        excel_frame = None

        if full:
            pdf_docs, pdf_warnings = _load_pdfs(docs_dir)
            excel_docs, excel_frame, excel_warnings = _read_excels(docs_dir)
            text_docs = _load_text_docs(docs_dir, warnings)
            warnings.extend(pdf_warnings)
            warnings.extend(excel_warnings)
            docs = pdf_docs + excel_docs + text_docs
            _normalize_source_metadata(docs, docs_dir)
            excel_files = _excel_files(docs_dir)
            excel_fingerprint = _excel_fingerprint(excel_files)
            _write_excel_cache(excel_frame, excel_fingerprint)
            with _EXCEL_FRAME_LOCK:
                _EXCEL_FRAME = excel_frame
                _EXCEL_FRAME_FP = excel_fingerprint
            try:
                client.delete_collection("company")
            except Exception:
                pass
            from llama_index.core import StorageContext, VectorStoreIndex
            from llama_index.vector_stores.chroma import ChromaVectorStore

            col = client.get_or_create_collection("company", metadata={"hnsw:space": "cosine"})
            if docs:
                store = ChromaVectorStore(chroma_collection=col)
                VectorStoreIndex.from_documents(docs, storage_context=StorageContext.from_defaults(vector_store=store))
        else:
            old_files = old.get("files", {}) if old else {}
            added, changed, removed = _diff_records(old_files, current)
            mode = "incremental" if (added or changed or removed) else "skipped"
            touched = set(added + changed)
            excel_changed = any(
                current.get(rel, old_files.get(rel, {})).get("kind") == "excel"
                for rel in set(added + changed + removed)
            )
            excel_files = _excel_files(docs_dir)
            excel_fingerprint = _excel_fingerprint(excel_files)
            if excel_changed or not _excel_cache_path(settings).exists():
                all_excel_docs, excel_frame, excel_warnings = _read_excels(docs_dir)
                warnings.extend(excel_warnings)
                _write_excel_cache(excel_frame, excel_fingerprint)
                with _EXCEL_FRAME_LOCK:
                    _EXCEL_FRAME = excel_frame
                    _EXCEL_FRAME_FP = excel_fingerprint
                if excel_changed:
                    docs.extend(
                        doc for doc in all_excel_docs
                        if doc.metadata.get("source_path") in touched
                    )
            normal_new = [
                docs_dir / rel
                for rel in added + changed
                if current.get(rel, {}).get("kind") == "pdf"
            ]
            scanned_new = [
                docs_dir / rel
                for rel in added + changed
                if current.get(rel, {}).get("kind") == "pdf_scanned"
            ]
            if normal_new or scanned_new:
                pdf_docs, pdf_warnings = _load_pdfs(
                    docs_dir, normal_files=normal_new, scanned_files=scanned_new
                )
                warnings.extend(pdf_warnings)
                docs.extend(pdf_docs)
            text_new = [
                docs_dir / rel
                for rel in added + changed
                if current.get(rel, {}).get("kind") == "text"
            ]
            if text_new:
                docs.extend(_load_text_docs(docs_dir, warnings, files=text_new))
            _normalize_source_metadata(docs, docs_dir)
            _delete_sources(col, removed + changed)
            if docs:
                from llama_index.core import StorageContext, VectorStoreIndex
                from llama_index.vector_stores.chroma import ChromaVectorStore

                store = ChromaVectorStore(chroma_collection=col)
                VectorStoreIndex.from_documents(docs, storage_context=StorageContext.from_defaults(vector_store=store))
            if excel_frame is None:
                excel_frame = _excel_frame()

        embeddings = col.count()
        _save_manifest(manifest_path, settings.embed_model, current, embeddings, docs_dir)
        check_embed(write=True)
        normal_pdfs, scanned_pdfs = _pdf_files(docs_dir)
        excel_files = _excel_files(docs_dir)
        result = {
            "mode": mode,
            "added": len(added),
            "changed": len(changed),
            "removed": len(removed),
            "pdfs": len(normal_pdfs) + len(scanned_pdfs),
            "scanned_pdfs": len(scanned_pdfs),
            "excels": len(excel_files),
            "excel_rows": int(len(excel_frame)) if excel_frame is not None else 0,
            "texts": len(_text_files(docs_dir)),
            "chunks": len(docs),
            "embeddings": embeddings,
            "sql_tables": _sql_table_names(),
            "warnings": warnings,
            "embed_model": settings.embed_model,
        }
        _LAST_INGEST.clear()
        _LAST_INGEST.update(result)
        return result


def metrics() -> dict:
    settings = get_settings()
    manifest_path = _manifest_path(settings)
    manifest = _load_manifest(manifest_path) or {}
    try:
        count = _collection().count()
        vector = "ok"
    except Exception as exc:
        count = -1
        vector = f"down: {exc}"[:200]
    cache_path = _excel_cache_path(settings)
    excel_rows = _LAST_INGEST.get("excel_rows")
    if excel_rows is None and cache_path.exists():
        try:
            conn = sqlite3.connect(str(cache_path))
            try:
                row = conn.execute("SELECT rows FROM _cache_meta LIMIT 1").fetchone()
                excel_rows = int(row[0]) if row else -1
            finally:
                conn.close()
        except Exception:
            excel_rows = -1
    bm25_value = _BM25_CACHE.get("value")
    bm25_cached = bool(bm25_value and bm25_value[0] is not None)
    bm25_docs = len(bm25_value[1]) if bm25_value else 0
    return {
        "uptime_sec": int(time.time() - _STARTED),
        "vector_store": vector,
        "embeddings": count,
        "manifest": {
            "exists": manifest_path.exists(),
            "files": len(manifest.get("files", {})),
            "embeddings": manifest.get("embeddings"),
            "updated_at": manifest.get("updated_at"),
        },
        "excel_cache": {
            "exists": cache_path.exists(),
            "bytes": cache_path.stat().st_size if cache_path.exists() else 0,
            "rows": excel_rows if excel_rows is not None else -1,
        },
        "bm25_cached": bm25_cached,
        "bm25_docs": bm25_docs,
        "tool_cache_entries": len(_TOOL_CACHE),
        "last_ingest": dict(_LAST_INGEST),
        "models": {
            "llm": settings.llm_model,
            "reasoning": settings.reasoning_model,
            "embed": settings.embed_model,
            "num_ctx": settings.num_ctx,
        },
        "retrieval": {
            "hybrid": settings.hybrid_enabled,
            "bm25_top_k": settings.bm25_top_k,
            "rrf_k": settings.rrf_k,
            "top_k": settings.top_k,
            "threshold": settings.rag_score_threshold,
            "rerank": settings.rerank_enabled,
        },
    }


def _parse_call(call: dict) -> tuple[str, dict]:
    fn = call.get("function") or {}
    name = fn.get("name") or ""
    args = fn.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except json.JSONDecodeError:
            args = {"query": args}
    if not isinstance(args, dict):
        args = {}
    return name, args


def _run_tool(name: str, args: dict, fallback: str, model: str | None = None) -> tuple[str, list]:
    query = str(args.get("query") or args.get("question") or fallback)
    cache_key = None
    if name in {"query_sql", "query_excel"}:
        settings = get_settings()
        cache_key = (
            name,
            model or settings.llm_model,
            _normalize_query(fallback),
            _manifest_stamp(settings),
            _file_stamp(settings.sql_path),
        )
        cached = _tool_cache_get(cache_key)
        if cached is not None:
            result, srcs = cached
            return result, list(srcs)
    try:
        if name == "search_docs":
            src = retrieve(query)
            result, srcs = format_context(src, []) or "無匹配文件", src
        elif name == "query_sql":
            result, srcs = "【SQL】\n" + query_sql(query, model), []
        elif name == "query_excel":
            result, srcs = "【Excel】\n" + query_excel(query, model), []
        else:
            return "未知工具", []
    except Exception as exc:
        return f"{name} 失敗：{exc}", []
    if (
        cache_key is not None
        and not result.startswith(f"{name} 失敗")
        and "Error:" not in result[:160]
    ):
        _tool_cache_set(cache_key, (result, list(srcs)))
    return result, srcs


async def _run_tool_timed(name: str, args: dict, fallback: str, model: str | None = None) -> tuple[str, list]:
    timeout = get_settings().tool_timeout
    started = time.perf_counter()
    if timeout <= 0:
        result = await asyncio.to_thread(_run_tool, name, args, fallback, model)
        log.info("tool %s model=%s %.2fs", name, model or "-", time.perf_counter() - started)
        return result
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(_run_tool, name, args, fallback, model),
            timeout=timeout,
        )
        log.info("tool %s model=%s %.2fs", name, model or "-", time.perf_counter() - started)
        return result
    except asyncio.TimeoutError:
        log.warning("tool %s timeout after %ss", name, timeout)
        return f"{name} 查詢超時（{timeout} 秒），請再試或收窄問題。", []


def tool_specs(enabled: list[str]) -> list[dict]:
    specs = []
    if "rag" in enabled:
        specs.append(
            {
                "type": "function",
                "function": {
                    "name": "search_docs",
                    "description": "Search company PDFs / handbook for policies, annual leave, sick leave, and reimbursement.",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                },
            }
        )
    if "sql" in enabled:
        specs.append(
            {
                "type": "function",
                "function": {
                    "name": "query_sql",
                    "description": (
                        "Read-only SQL over staff (name, department, title) and sales "
                        "(product, month, amount, region). Use for any staff / department / "
                        "headcount / sales question BEFORE answering. Department values use "
                        "short forms: 工程, 銷售, 人事."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                },
            }
        )
    if "excel" in enabled:
        specs.append(
            {
                "type": "function",
                "function": {
                    "name": "query_excel",
                    "description": "Query sales.xlsx for product / month / amount / region questions. Use before answering sales questions.",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                },
            }
        )
    return specs


def build_messages(agent: dict, history: list[dict], message: str, sources: list[dict], notes: list[str], empty_note: bool) -> list[dict]:
    system = ((agent.get("system_prompt") or "").strip() + "\n" + CITATION_RULE).strip()
    ctx = format_context(sources, notes)
    if ctx:
        system += "\n\n【資料】\n" + ctx
    elif empty_note:
        system += "\n\n而家未檢索到公司資料。如果問題需要公司事實，就講你未有資料，唔好估。"
    msgs = [{"role": "system", "content": system}]
    for item in history[-20:]:
        if item.get("role") in {"user", "assistant"} and item.get("content"):
            msgs.append({"role": item["role"], "content": item["content"]})
    msgs.append({"role": "user", "content": message})
    return msgs


def _allowed(name: str, enabled: set[str]) -> bool:
    return {
        "search_docs": "rag" in enabled,
        "query_sql": "sql" in enabled,
        "query_excel": "excel" in enabled,
    }.get(name, False)


def _think_flag(model: str) -> bool:
    return model == get_settings().reasoning_model


async def _content_stream(model: str, messages: list[dict]):
    async for chunk in stream_chat(model, messages, tools=None, think=_think_flag(model)):
        if chunk.get("thinking"):
            yield ("thinking", chunk["thinking"])
        if chunk["content"]:
            yield ("token", chunk["content"])


async def _tool_loop(agent: dict, message: str, messages: list[dict], specs: list[dict], sources: list[dict]):
    enabled = set(agent.get("tools") or [])
    tool_model = get_settings().tool_model or agent["model"]
    for round_i in range(3):
        content: list[str] = []
        calls: list[dict] = []
        async for chunk in stream_chat(agent["model"], messages, tools=specs if round_i < 2 else None, think=_think_flag(agent["model"])):
            if chunk.get("thinking"):
                yield ("thinking", chunk["thinking"])
            if chunk["content"]:
                content.append(chunk["content"])
                if not calls:
                    yield ("token", chunk["content"])
            if chunk["tool_calls"]:
                calls.extend(chunk["tool_calls"])
        if not calls:
            return
        unique = []
        seen = set()
        for call in calls:
            name, args = _parse_call(call)
            key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
            if not name or key in seen:
                continue
            seen.add(key)
            unique.append((name, args, call))
        messages.append({"role": "assistant", "content": "".join(content), "tool_calls": [item[2] for item in unique]})
        for name, args, _call in unique:
            if not _allowed(name, enabled):
                result, srcs = "工具未開", []
            else:
                yield ("status", _STATUS.get(name, "正在查"))
                result, srcs = await _run_tool_timed(name, args, message, tool_model)
            if srcs:
                _merge(sources, srcs)
                yield ("sources", list(sources))
            messages.append({"role": "tool", "content": result or "無結果"})


async def _heuristic(agent: dict, message: str, history: list[dict], sources: list[dict], notes: list[str]):
    extra = list(notes)
    enabled = agent.get("tools") or []
    tool_model = get_settings().tool_model or agent["model"]
    if "sql" in enabled and wants_sql(message):
        yield ("status", "正在查 SQL")
        note, _srcs = await _run_tool_timed("query_sql", {"query": message}, message, tool_model)
        extra.append(note)
    if "excel" in enabled and wants_excel(message):
        yield ("status", "正在查表格")
        note, _srcs = await _run_tool_timed("query_excel", {"query": message}, message, tool_model)
        extra.append(note)
    messages = build_messages(agent, history, message, sources, extra, empty_note=not sources and not extra)
    async for item in _content_stream(agent["model"], messages):
        yield item


async def _stream_function(message: str, history: list[dict], agent: dict):
    from app.ollama_client import list_models

    try:
        await list_models()
    except ServiceDown as exc:
        raise ServiceDown(str(exc)) from exc
    settings = get_settings()
    sources: list[dict] = []
    notes: list[str] = []
    enabled = agent.get("tools") or []
    fast = _fast_tool(message, enabled) if settings.fast_tool else None
    if fast:
        yield ("status", _STATUS.get(fast, "正在查"))
        result, srcs = await _run_tool_timed(
            fast,
            {"query": message},
            message,
            settings.tool_model or agent["model"],
        )
        if srcs:
            sources = srcs
            yield ("sources", list(sources))
        messages = build_messages(agent, history, message, sources, [], empty_note=False)
        messages[0]["content"] += (
            "\n\n【工具結果】\n"
            + result
            + "\n\n只根據以上工具結果答最終答案；唔好重複 SQL、表格或原始輸出，唔好提工具。"
        )
        async for item in _content_stream(agent["model"], messages):
            yield item
        return
    retrieved = "rag" in enabled and should_retrieve(message)
    if retrieved:
        try:
            sources = await asyncio.to_thread(retrieve, message)
        except ServiceDown as exc:
            notes.append(str(exc))
        if sources:
            yield ("sources", list(sources))
    messages = build_messages(agent, history, message, sources, notes, empty_note=retrieved and not sources and not notes)
    try:
        async for item in _tool_loop(agent, message, messages, tool_specs(enabled), sources):
            yield item
    except ToolUnsupported:
        async for item in _heuristic(agent, message, history, sources, notes):
            yield item


def _react_answer(agent: dict, prompt: str) -> str:
    li_agent = build_agent("react", agent["model"], agent.get("system_prompt") or "", agent.get("tools") or [])
    if hasattr(li_agent, "chat"):
        return str(li_agent.chat(prompt))
    if hasattr(li_agent, "run"):

        async def _go():
            handler = li_agent.run(user_msg=prompt)
            result = await handler
            return str(getattr(result, "response", result))

        return asyncio.run(_go())
    raise ServiceDown("ReActAgent 叫唔到")


async def _stream_react(message: str, history: list[dict], agent: dict):
    sources: list[dict] = []
    notes: list[str] = []
    if "rag" in (agent.get("tools") or []) and should_retrieve(message):
        try:
            sources = await asyncio.to_thread(retrieve, message)
        except Exception as exc:
            notes.append(str(exc))
    prompt = message
    if history:
        prev = "\n".join(f"{item['role']}: {item['content']}" for item in history[-8:])
        prompt = prev + "\nuser: " + message
    ctx = format_context(sources, notes)
    if ctx:
        prompt = "【資料】\n" + ctx + "\n\n" + prompt
    try:
        text = await asyncio.to_thread(_react_answer, agent, prompt)
    except Exception as exc:
        log.warning("react fallback: %s", exc)
        async for item in _stream_function(message, history, agent):
            yield item
        return
    if not text:
        text = "無回答，請再試。"
    if sources:
        yield ("sources", sources)
    for i in range(0, len(text), 16):
        yield ("token", text[i : i + 16])


async def stream_reply(*, message: str, history: list[dict], agent: dict):
    if get_settings().agent_mode == "react":
        async for item in _stream_react(message, history, agent):
            yield item
        return
    async for item in _stream_function(message, history, agent):
        yield item
