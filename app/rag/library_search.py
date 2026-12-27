"""在本轮已核验的论文批次内联合查找、发现论文或逐篇比较。"""

import hashlib
from collections import defaultdict

import httpx
from fastapi import HTTPException

from app import observability as obs
from app.rag.ranking import deduplicate_by_similarity, reciprocal_rank_fusion
from app.rag.store import Scope


def pooled(service, owner, rows, query, strategy, limit, library):
    """统一统计 BM25，向量只查模型匹配的批次，先按论文去重再截断。"""
    index = service.retrieval()
    scopes = [Scope(owner, pid, r.active_ingestion_id) for pid, r in rows.items()]
    sparse = index.sparse(owner, scopes, query)
    compatible = [s for s in scopes if rows[s.paper_id].embedding_model
                  and rows[s.paper_id].embedding_model == service.processor.model]
    dense, mode, warnings = [], "bm25", []
    if compatible:
        try:
            vector = service.processor.embed([query])[0]
            result = index.dense(owner, compatible, service.processor.model, vector, library=library)
            dense, mode = result.hits, result.strategy
            if result.fallback:
                warnings.append("向量检索回退到精确模式 " + result.fallback)
        except (ValueError, TypeError, KeyError, IndexError, httpx.HTTPError, ConnectionError, TimeoutError):
            warnings.append("向量服务暂不可用，仅使用关键词检索。")
    if len(compatible) < len(scopes):
        warnings.append("部分或全部论文仅使用关键词检索。")
    fused = reciprocal_rank_fusion([dense, sparse], limit=100)
    metadata = service.store.matched_chunks(owner, scopes, [hit["chunk_id"] for hit in fused])
    if len(metadata) != len(fused):
        raise HTTPException(503, "检索结果与目录不符。")
    groups = defaultdict(list)
    for hit in fused:
        groups[metadata[hit["chunk_id"]]["paper_id"]].append(hit)
    kept = {h["chunk_id"] for group in groups.values() for h in deduplicate_by_similarity(group)}
    candidates = [{**metadata[h["chunk_id"]], "score": h["rrf_score"]} for h in fused if h["chunk_id"] in kept]
    if strategy != "discover":
        candidates = candidates[:max(20, limit)]
    # 一次回查全部正文，目录哈希一致后才能交给重排器。
    if candidates:
        records = index.contents(owner, scopes, [c["chunk_id"] for c in candidates])
        for c, rec in zip(candidates, records, strict=True):
            if (rec["paper_id"] != c["paper_id"] or rec["ingestion_id"] != c["ingestion_id"]
                    or rec["section_type"] != c["section_type"]
                    or hashlib.sha256(rec["text"].encode()).hexdigest() != c.pop("text_sha256")):
                raise HTTPException(503, "切片内容校验失败。")
            c["text"] = rec["text"]
    obs.mark(candidates=len(candidates))
    if service.settings.reranker_url and candidates:
        try:
            candidates = service.processor.rerank(query, candidates, len(candidates))
        except Exception:
            warnings.append("重排服务不可用，按融合顺序显示。")
    if strategy == "discover":
        by_paper = {}
        for item in candidates:
            by_paper.setdefault(item["paper_id"], item)
        candidates = list(by_paper.values())
    return {"results": candidates[:limit], "mode": mode, "warnings": warnings, "coverage": []}


def search(service, owner, rows, query, strategy, limit, library):
    with obs.observe("retrieval", "multi", strategy=strategy, papers=len(rows)):
        data = _search(service, owner, rows, query, strategy, limit, library)
        obs.mark(count=len(data["results"]))
        return data


def _search(service, owner, rows, query, strategy, limit, library):
    if strategy != "compare":
        return pooled(service, owner, rows, query, strategy, limit, library)
    results, coverage, warnings, vectors = [], [], [], {}
    for pid, row in rows.items():
        group = service.search(owner, pid, query=query, section_type=None, ingestion_id=row.active_ingestion_id,
                               top_k=limit, query_vectors=vectors)
        warnings.extend(group["warnings"])
        coverage.append({"paper_id": pid, "title": row.title, "count": len(group["results"]), "mode": group["mode"]})
        for item in group["results"]:
            results.append({**item, "paper_title": row.title})
    return {"results": results, "mode": "per_paper", "warnings": list(dict.fromkeys(warnings)), "coverage": coverage}
