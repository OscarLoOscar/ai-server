"""Cross-lingual reranker（BAAI/bge-reranker-v2-m3）—— lazy-loaded，fail-safe。

檢索完之後用 cross-encoder 重新打分 + 排序，跨語言精準度更高。
如果 FlagEmbedding 未裝 / 模型未 download / load 失敗，會 fallback 返 embedding 分數，
唔會整冧成個 RAG 流程。
"""
from __future__ import annotations

import logging
from functools import lru_cache

log = logging.getLogger("ai-server.rag.reranker")


@lru_cache(maxsize=1)
def get_reranker(model_name: str):
    """Lazy-load FlagReranker（heavy，torch + transformers，只 load 一次）。"""
    from FlagEmbedding import FlagReranker

    log.info("loading cross-lingual reranker: %s", model_name)
    try:
        return FlagReranker(model_name, use_fp16=True)
    except TypeError:
        return FlagReranker(model_name)


def rerank(query: str, docs: list[dict], model_name: str) -> list[dict]:
    """用 cross-encoder 重新打分 + 排序。失敗就原樣返回（fallback embedding 分）。"""
    if len(docs) < 2:
        return docs
    try:
        reranker = get_reranker(model_name)
        pairs = [[query, d.get("content") or d["snippet"]] for d in docs]
        scores = reranker.compute_score(pairs, normalize=True)
        for d, s in zip(docs, scores):
            d["rerank_score"] = float(s)
        docs.sort(key=lambda d: d.get("rerank_score", d.get("score", 0.0)), reverse=True)
    except Exception as exc:
        log.warning("reranker unavailable, fallback to embedding score: %s", exc)
    return docs
