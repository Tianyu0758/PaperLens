"""沿用原版 RRF 融合和向量相似度去重，只处理已经按账号、论文和批次过滤的候选。"""

import math


def reciprocal_rank_fusion(
    result_lists: list[list[dict]], *, rrf_k: int = 60, limit: int = 20
) -> list[dict]:
    fused: dict[str, dict] = {}
    for results in result_lists:
        for rank, item in enumerate(results, start=1):
            chunk_id = item["chunk_id"]
            if chunk_id not in fused:
                fused[chunk_id] = {**item, "rrf_score": 0.0}
            else:
                for key, value in item.items():
                    fused[chunk_id].setdefault(key, value)
            fused[chunk_id]["rrf_score"] += 1.0 / (rrf_k + rank)
    return sorted(
        fused.values(), key=lambda item: (-item["rrf_score"], item["chunk_id"])
    )[:limit]


def cosine_similarity(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return dot / (left_norm * right_norm)


def deduplicate_by_similarity(
    items: list[dict], threshold: float = 0.95
) -> list[dict]:
    kept: list[dict] = []
    for item in items:
        embedding = item.get("embedding")
        if embedding is None:
            kept.append(item)
            continue
        if any(
            other.get("embedding") is not None
            and cosine_similarity(embedding, other["embedding"]) > threshold
            for other in kept
        ):
            continue
        kept.append(item)
    return kept
