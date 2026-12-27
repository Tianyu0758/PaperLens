"""旧版文件 BM25，仅供比较 PostgreSQL 的分数与排序。"""

import json
import math
from collections import Counter, defaultdict
from dataclasses import asdict
from pathlib import Path

from app.rag.indexes import terms
from app.rag.store import Scope


def build_bm25(folder: Path, scope: Scope, chunks: list[dict]):
    postings = defaultdict(list)
    lengths = {}
    for item in chunks:
        freq = Counter(terms(item["text"]))
        cid = item["chunk_id"]
        lengths[cid] = freq.total()
        for word, count in freq.items():
            postings[word].append((cid, count))
    data = {"scope": asdict(scope), "lengths": lengths, "postings": postings}
    (folder / "bm25.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def sparse_search(folder: Path, scope: Scope, query: str, allowed: set[str], limit: int = 50):
    data = json.loads((folder / "bm25.json").read_text(encoding="utf-8"))
    if data["scope"] != asdict(scope) or not allowed.issubset(data["lengths"]):
        raise ValueError("BM25 批次不一致")
    size = len(allowed)
    average = (sum(data["lengths"][cid] for cid in allowed) / size) or 1
    scores = defaultdict(float)
    for word in sorted(set(terms(query))):
        hits = [(cid, tf) for cid, tf in data["postings"].get(word, []) if cid in allowed]
        idf = math.log1p((size - len(hits) + 0.5) / (len(hits) + 0.5))
        for cid, count in hits:
            norm = 1.2 * (0.25 + 0.75 * data["lengths"][cid] / average)
            scores[cid] += idf * 2.2 * count / (count + norm)
    return [{"chunk_id": cid, "bm25_score": score} for cid, score in
            sorted(scores.items(), key=lambda x: (-x[1], x[0]))[:limit]]
