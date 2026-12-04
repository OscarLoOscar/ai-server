from __future__ import annotations

import zipfile
from xml.sax.saxutils import escape

import pytest
from sqlalchemy import text

from app.rag.engine import format_context, should_retrieve, wants_excel, wants_sql


def _write_docx(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    paras = "".join(
        f"<w:p><w:r><w:t>{escape(line)}</w:t></w:r></w:p>"
        for line in text.splitlines() or [""]
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{paras}<w:sectPr/></w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr("[Content_Types].xml", content_types)
        zipped.writestr("_rels/.rels", rels)
        zipped.writestr("word/document.xml", document)


def test_citation_block_includes_file_and_snippet():
    text_block = format_context([{"file": "handbook.pdf", "snippet": "每年 14 日年假"}], ["【SQL】\n3"])
    assert "handbook.pdf" in text_block
    assert "每年 14 日年假" in text_block
    assert "【SQL】" in text_block


def test_context_uses_full_chunk_content():
    text_block = format_context(
        [{"file": "big.pdf", "snippet": "filler", "content": "filler ... ORION-SAFETY: BLUE-FALCON-42"}],
        [],
    )
    assert "BLUE-FALCON-42" in text_block


def test_retrieve_skips_greetings():
    assert should_retrieve("你好") is False
    assert should_retrieve("hello") is False
    assert should_retrieve("年假有幾多日") is True
    assert wants_sql("茶葉蛋賣咗幾多") is True
    assert wants_excel("睇下銷售表") is True


def test_sql_is_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("SQL_DATABASE_PATH", str(tmp_path / "company.sqlite"))
    monkeypatch.setenv("DOCS_DIR", str(tmp_path / "docs"))
    from app.config import get_settings
    from app.rag.engine import ro_engine
    from app.rag.samples import ensure_samples

    get_settings.cache_clear()
    ensure_samples()
    engine = ro_engine(get_settings().sql_path)
    with engine.connect() as conn:
        before = conn.execute(text("SELECT COUNT(*) FROM staff")).scalar()
        assert before >= 1
        failed = False
        try:
            conn.execute(text("INSERT INTO staff (name, department, title) VALUES ('x','y','z')"))
            conn.commit()
        except Exception:
            failed = True
        after = conn.execute(text("SELECT COUNT(*) FROM staff")).scalar()
    assert failed or after == before
    assert after == before


def test_llamaindex_agent_wires():
    from app.rag.engine import build_agent

    try:
        agent = build_agent("function", "qwen3:32b", "你係助手", ["rag"])
    except ImportError:
        pytest.skip("llama-index not installed")
    assert agent is not None


def test_excel_documents_carry_file_name(tmp_path):
    from app.rag.engine import _load_excels
    from app.rag.samples import write_sales_xlsx

    docs_dir = tmp_path / "docs"
    write_sales_xlsx(docs_dir / "sales.xlsx")
    docs = _load_excels(docs_dir)
    assert docs
    assert all(doc.metadata.get("file_name") == "sales.xlsx" for doc in docs)


def test_run_tool_passes_agent_model(monkeypatch):
    from app.rag import engine

    seen = {}

    def fake_query_sql(question, model=None):
        seen["model"] = model
        return "ok"

    monkeypatch.setattr(engine, "query_sql", fake_query_sql)
    text, sources = engine._run_tool("query_sql", {"query": "x"}, "x", "qwen3:32b")
    assert seen["model"] == "qwen3:32b"
    assert "ok" in text
    assert sources == []


def test_text_documents_are_loaded(tmp_path):
    from app.rag.engine import _load_text_docs

    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "a.txt").write_text("hello txt", encoding="utf-8")
    (docs_dir / "b.md").write_text("# hello md", encoding="utf-8")
    _write_docx(docs_dir / "c.docx", "hello docx")

    warnings: list[str] = []
    docs = _load_text_docs(docs_dir, warnings)
    names = {doc.metadata.get("file_name") for doc in docs}
    assert {"a.txt", "b.md", "c.docx"} <= names
    assert any("hello docx" in doc.text for doc in docs)


def test_pdf_files_recursive(tmp_path):
    from app.rag.engine import _pdf_files

    (tmp_path / "top.pdf").write_bytes(b"")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "nested.pdf").write_bytes(b"")
    (tmp_path / "scanned").mkdir()
    (tmp_path / "scanned" / "scan.pdf").write_bytes(b"")

    normal, scanned = _pdf_files(tmp_path)
    assert {path.name for path in normal} == {"top.pdf", "nested.pdf"}
    assert {path.name for path in scanned} == {"scan.pdf"}


def test_recursive_text_and_excel_files(tmp_path):
    from app.rag.engine import _excel_files, _text_files

    nested = tmp_path / "sub"
    nested.mkdir()
    (nested / "a.txt").write_text("a", encoding="utf-8")
    (nested / "b.md").write_text("b", encoding="utf-8")
    (nested / "c.xlsx").write_bytes(b"")

    assert {path.name for path in _text_files(tmp_path)} == {"a.txt", "b.md"}
    assert {path.name for path in _excel_files(tmp_path)} == {"c.xlsx"}


def test_excel_cache_roundtrip(tmp_path, monkeypatch):
    from app.config import get_settings
    from app.rag.engine import (
        _excel_files,
        _excel_fingerprint,
        _read_excel_cache,
        _read_excels,
        _write_excel_cache,
    )
    from app.rag.samples import write_sales_xlsx

    docs_dir = tmp_path / "docs"
    write_sales_xlsx(docs_dir / "sales.xlsx")
    monkeypatch.setenv("DOCS_DIR", str(docs_dir))
    get_settings.cache_clear()

    docs, frame, warnings = _read_excels(docs_dir)
    assert docs
    assert not warnings
    files = _excel_files(docs_dir)
    fingerprint = _excel_fingerprint(files)
    _write_excel_cache(frame, fingerprint)
    loaded = _read_excel_cache(fingerprint)
    assert loaded is not None
    assert len(loaded) == len(frame)
    assert "來源" in loaded.columns


def test_incremental_diff_records():
    from app.rag.engine import _diff_records

    old = {"a.pdf": {"hash": "1"}, "b.pdf": {"hash": "2"}}
    current = {"a.pdf": {"hash": "3"}, "c.pdf": {"hash": "4"}}
    added, changed, removed = _diff_records(old, current)
    assert added == ["c.pdf"]
    assert changed == ["a.pdf"]
    assert removed == ["b.pdf"]


def test_manifest_roundtrip(tmp_path):
    from app.rag.engine import _load_manifest, _save_manifest

    path = tmp_path / "ingest_manifest.json"
    records = {"a.pdf": {"hash": "x", "kind": "pdf"}}
    _save_manifest(path, "bge-m3", records, 7, tmp_path)
    loaded = _load_manifest(path)
    assert loaded is not None
    assert loaded["files"] == records
    assert loaded["embeddings"] == 7
    assert loaded["embed_model"] == "bge-m3"
    assert loaded["docs_dir"] == str(tmp_path.resolve())


def test_hybrid_tokens_and_filters():
    from app.rag.engine import _matches_filters, _tokens

    tokens = _tokens("POPO DOC-0042 人事部")
    assert "doc-0042" in tokens
    assert "人事" in tokens
    assert "事部" in tokens
    assert _matches_filters({"department": "HR"}, {"department": "HR"})
    assert not _matches_filters({"department": "HR"}, {"department": "Sales"})
    assert _matches_filters({"department": "HR"}, None)


def test_merge_hybrid_rrf():
    from app.rag.engine import _merge_hybrid

    vector = [
        {"file": "a.pdf", "snippet": "alpha", "content": "alpha", "score": 0.9},
        {"file": "b.pdf", "snippet": "beta", "content": "beta", "score": 0.8},
    ]
    bm25 = [
        {"file": "b.pdf", "snippet": "beta", "content": "beta", "score": 5.0, "bm25_score": 5.0},
        {"file": "c.pdf", "snippet": "gamma", "content": "gamma", "score": 3.0, "bm25_score": 3.0},
    ]
    merged = _merge_hybrid(vector, bm25, 10, 60)
    assert [item["file"] for item in merged][:3] == ["b.pdf", "a.pdf", "c.pdf"]
    assert merged[0]["_rrf"] > merged[1]["_rrf"]


def test_fast_tool_and_normalize():
    from app.rag.engine import _fast_tool, _normalize_query

    assert _fast_tool("人事部有邊個？", ["sql", "excel"]) == "query_sql"
    assert _fast_tool("年假幾多日", ["sql", "rag"]) is None
    assert _fast_tool("睇 excel 銷售表", ["excel"]) == "query_excel"
    assert _fast_tool("hello", ["sql"]) is None
    assert _normalize_query("  DOC-0042？！ ") == "doc-0042"
