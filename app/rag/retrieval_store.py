"""独立的 PostgreSQL 仓库。只接受服务端给出的账号及批次配对，不自行扩大检索范围。"""
# 实现切片写入、词频统计、BM25 计算、向量检索等操作
import hashlib
import math
from collections import Counter
from dataclasses import asdict, dataclass
from itertools import batched
from uuid import UUID

import sqlalchemy as sa
from pgvector import Vector
from pgvector.sqlalchemy import VECTOR
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import Session, sessionmaker

from ..db.models.retrieval import BM25Posting as Posting
from ..db.models.retrieval import ChunkContent as Content
from ..db.models.retrieval import HNSW_DIM, HNSW_MODEL
from .indexes import terms
from .store import Scope


@dataclass(frozen=True)
class DenseResult:
    hits: list[dict]
    strategy: str
    fallback: str | None = None


def _vector(values: list[float]) -> list[float]:
    # 以 pgvector 实际保存的 float32 做合法性检查和重试比对。
    try:
        result = Vector(values).to_list()
    except (ValueError, OverflowError, TypeError) as exc:
        raise ValueError("向量格式错误") from exc
    if not result or not any(result) or not all(map(math.isfinite, result)):
        raise ValueError("向量必须非零且每个值都有限")
    return result


def _range(owner: str, scopes: list[Scope], section: str | None = None):
    if any(item.user_id != owner for item in scopes):
        raise PermissionError("请求范围包含未授权批次")
    pairs = {(s.paper_id, s.ingestion_id) for s in scopes}
    if len({p for p, _ in pairs}) != len(pairs):
        raise ValueError("同一篇论文不能同时检索多个批次")
    # 按配对过滤，不能把论文 ID 和批次 ID 分别放进两个 IN 条件。
    filters = [Content.user_id == owner,
               sa.tuple_(Content.paper_id, Content.ingestion_id).in_(sorted(pairs))]
    if section is not None:
        filters.append(Content.section_type == section)
    return sa.and_(*filters)


def _limit(value: int) -> int:
    if not 1 <= value <= 50:
        raise ValueError("候选数应在 1 到 50 之间")
    return value


def _prepare(scope: Scope, chunks: list[dict], model: str | None, vectors: list[list[float]] | None):
    if not chunks or (model is None) != (vectors is None):
        raise ValueError("需要非空切片，模型与向量必须同时提供或省略")
    if vectors is not None and (not model.strip() or len(chunks) != len(vectors)):
        raise ValueError("模型名或向量数与批次不匹配")
    rows, frequencies = {}, {}
    dimension = None
    for index, item in enumerate(chunks):
        cid = item["chunk_id"]
        if str(UUID(cid)) != cid or cid in rows:
            raise ValueError("切片 ID 非法或重复")
        vector = _vector(vectors[index]) if vectors is not None else None
        if vector is not None:
            dimension = dimension or len(vector)
            if len(vector) != dimension:
                raise ValueError("同一批次向量维度不一致")
        counts = Counter(terms(item["text"]))
        frequencies[cid] = counts
        rows[cid] = dict(**asdict(scope), chunk_id=cid, section_type=item["section_type"],
                         text=item["text"], token_count=counts.total(),
                         embedding_model=model, embedding_dim=dimension, embedding=vector)
    return rows, frequencies


def _verify(db: Session, where, rows, frequencies):
    # 只在写入和重试时逐项核对。查询路径不加载整批正文和向量。
    query = sa.select(*(getattr(Content, key) for key in next(iter(rows.values())))).where(where)
    seen = set()
    for record in db.execute(query.execution_options(yield_per=128)).mappings():
        item = dict(record)
        # pgvector 文本协议返回能还原 float32 的短小数，转回同一精度再做逐值比对。
        if item["embedding"] is not None:
            item["embedding"] = _vector(item["embedding"])
        if rows.get(item["chunk_id"]) != item:
            raise ValueError("批次内容不一致，请使用新的入库批次")
        seen.add(item["chunk_id"])
    if seen != rows.keys():
        raise ValueError("批次切片集合不一致")
    postings = sa.select(Posting.chunk_id, Posting.term, Posting.tf).join(
        Content, Content.chunk_id == Posting.chunk_id
    ).where(where)
    matched = 0
    for cid, term, tf in db.execute(postings.execution_options(yield_per=3000)):
        if frequencies[cid].get(term) != tf:
            raise ValueError("倒排词频不一致")
        matched += 1
    if matched != sum(len(freq) for freq in frequencies.values()):
        raise ValueError("倒排记录缺失")


def _sparse_query(where, owner, words, limit):
    # 语料统计必须包含范围内未命中查询词的切片，文档频率只统计命中该词的切片。
    stats = sa.select(
        sa.func.count().label("size"),
        sa.cast(sa.func.avg(Content.token_count), sa.Float).label("avg_len"),
    ).where(where).cte("stats")
    hits = (
        sa.select(Posting.chunk_id, Posting.term, Posting.tf, Content.token_count,
                  sa.func.count().over(partition_by=Posting.term).label("df"))
        .join(Content, Content.chunk_id == Posting.chunk_id)
        .where(where, Posting.user_id == owner, Posting.term.in_(words))
        .subquery()
    )
    h = hits.c
    idf = sa.func.ln((stats.c.size + 1.0) / (sa.cast(h.df, sa.Float) + 0.5))
    norm = 1.2 * (0.25 + 0.75 * h.token_count / sa.func.nullif(stats.c.avg_len, 0))
    weight = idf * 2.2 * h.tf / (h.tf + norm)
    score = sa.func.sum(aggregate_order_by(weight, h.term.collate("C"))).label("bm25_score")
    return (sa.select(h.chunk_id, score).select_from(hits.join(stats, sa.true()))
            .group_by(h.chunk_id).order_by(score.desc(), h.chunk_id).limit(limit))


def _dense_query(where, model, vector, limit, approximate):
    embedding = Content.embedding
    if approximate:
        # 精确匹配迁移中定义的部分表达式索引，避免预编译的通用计划丢失谓词。
        embedding = sa.cast(embedding, VECTOR(HNSW_DIM))
        model = sa.literal(HNSW_MODEL, literal_execute=True)
        dimension = sa.literal(HNSW_DIM, literal_execute=True)
    else:
        dimension = len(vector)
    distance = embedding.cosine_distance(vector).label("distance")
    filters = sa.and_(where, Content.embedding_model == model, Content.embedding_dim == dimension,
                      Content.embedding.is_not(None))
    # 精确分支刻意不按裸距离算子排序，避免未来的近似索引改变精读语义。
    order = [distance] if approximate else [distance + 0.0, Content.chunk_id]
    return (sa.select(Content.chunk_id, distance, Content.embedding).where(filters)
            .order_by(*order).limit(limit))


class RetrievalStore:
    def __init__(self, engine: sa.Engine):
        self.sessions = sessionmaker(engine, expire_on_commit=False)

    def write_batch(self, owner: str, scope: Scope, chunks: list[dict], *,
                    model: str | None = None, vectors: list[list[float]] | None = None, guard=None) -> bool:
        """完全相同的批次重试返回 False。不同内容不能覆盖已有数据。"""
        where = _range(owner, [scope])
        rows, frequencies = _prepare(scope, chunks, model, vectors)
        with self.sessions.begin() as db:
            self._lock(db, scope)
            if guard:
                guard()
            exists = db.scalar(sa.select(Content.chunk_id).where(where).limit(1))
            if not exists:
                for group in batched(rows.values(), 128):
                    db.execute(sa.insert(Content.__table__), list(group))
                binding = asdict(scope)
                postings = (dict(**binding, chunk_id=cid, term=term, tf=tf)
                            for cid, counts in frequencies.items() for term, tf in counts.items())
                for group in batched(postings, 3000):
                    db.execute(sa.insert(Posting.__table__), list(group))
            _verify(db, where, rows, frequencies)
            if guard:
                guard()
            return not exists

    @staticmethod
    def _lock(db: Session, scope: Scope):
        db.execute(sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:batch, 1))"),
                   {"batch": scope.ingestion_id})

    @staticmethod
    def _verified_rows(db, where, directory):
        """校验 SQLite 目录和 PG 内容的一一对应关系，再按原切片顺序返回。"""
        if not directory:
            raise ValueError("切片目录为空")
        rows = {r.chunk_id: r for r in db.scalars(sa.select(Content).where(where))}
        if len(rows) != len(directory) or set(rows) != {c["chunk_id"] for c in directory}:
            raise ValueError("切片集合不匹配")
        ordered = [rows[c["chunk_id"]] for c in directory]
        for row, item in zip(ordered, directory, strict=True):
            if (row.section_type != item["section_type"]
                    or hashlib.sha256(row.text.encode()).hexdigest() != item["text_sha256"]):
                raise ValueError("切片正文或章节不匹配")
        if len({(row.embedding_model, row.embedding_dim) for row in ordered}) != 1:
            raise ValueError("向量批次不完整")
        return ordered

    def batch_data(self, owner: str, scope: Scope, directory: list[dict], *, verify_index=False):
        """首次生成、重启核对和回收站恢复共用。不会跨模型调用保留连接。"""
        where = _range(owner, [scope])
        with self.sessions() as db:
            rows = self._verified_rows(db, where, directory)
            first = rows[0]
            if verify_index:
                items = [dict(chunk_id=r.chunk_id, text=r.text, section_type=r.section_type) for r in rows]
                vectors = [r.embedding for r in rows] if first.embedding_dim else None
                _verify(db, where, *_prepare(scope, items, first.embedding_model, vectors))
            return [r.text for r in rows], first.embedding_model, first.embedding_dim

    def fill_embeddings(self, owner: str, scope: Scope, directory: list[dict], model: str,
                        vectors: list[list[float]], *, guard=None) -> int:
        """只补空向量。相同结果可重放，冲突结果和不完整的向量组一律拒绝。"""
        where = _range(owner, [scope])
        if not model.strip() or not directory or len(directory) != len(vectors):
            raise ValueError("向量数量或模型不匹配")
        values = [_vector(v) for v in vectors]
        dim = len(values[0])
        if any(len(v) != dim for v in values):
            raise ValueError("同批向量维度不一致")
        with self.sessions.begin() as db:
            self._lock(db, scope)
            if guard:
                guard()
            rows = self._verified_rows(db, where, directory)
            if rows[0].embedding_model is None:
                table = Content.__table__
                # executemany 禁用展开式 IN 参数，单批次写入直接绑定完整归属。
                write = (sa.update(table).where(table.c.user_id == owner, table.c.paper_id == scope.paper_id,
                                               table.c.ingestion_id == scope.ingestion_id,
                                               table.c.chunk_id == sa.bindparam("cid"),
                                               table.c.embedding.is_(None))
                         .values(embedding_model=model, embedding_dim=dim,
                                 embedding=sa.bindparam("vec", type_=VECTOR())))
                pairs = (dict(cid=row.chunk_id, vec=v) for row, v in zip(rows, values, strict=True))
                for group in batched(pairs, 128):
                    db.execute(write, list(group))
                db.expire_all()
                rows = self._verified_rows(db, where, directory)
            for r, value in zip(rows, values, strict=True):
                if r.embedding_model != model or r.embedding_dim != dim or _vector(r.embedding) != value:
                    raise ValueError("已保存的向量与提交结果不一致")
            if guard:
                guard()
        return dim

    def delete_batch(self, owner: str, scope: Scope) -> int:
        """上层确认批次可清理后调用。联合外键级联清除同一批次的倒排记录。"""
        where = _range(owner, [scope])
        with self.sessions.begin() as db:
            self._lock(db, scope)
            return db.execute(sa.delete(Content).where(where)).rowcount

    def contents(self, owner: str, scopes: list[Scope], ids: list[str]) -> list[dict]:
        """按候选顺序返回原文，有一个 ID 越界或缺失就拒绝整批返回。"""
        where = _range(owner, scopes)
        if not ids:
            return []
        query = sa.select(Content.chunk_id, Content.paper_id, Content.ingestion_id,
                          Content.section_type, Content.text).where(where, Content.chunk_id.in_(ids))
        with self.sessions() as db:
            rows = {item.chunk_id: dict(item) for item in db.execute(query).mappings()}
        if rows.keys() != set(ids):
            raise LookupError("切片不存在或不在允许范围内")
        return [rows[cid] for cid in ids]

    def sparse(self, owner: str, scopes: list[Scope], question: str, *,
               section: str | None = None, limit: int = 50) -> list[dict]:
        where = _range(owner, scopes, section)
        words = sorted(set(terms(question)))
        if not scopes or not words:
            return []
        with self.sessions() as db:
            rows = db.execute(_sparse_query(where, owner, words, _limit(limit)))
            return [dict(chunk_id=cid, bm25_score=float(score)) for cid, score in rows]

    def dense(self, owner: str, scopes: list[Scope], model: str, vector: list[float], *,
              library: bool = False, section: str | None = None, limit: int = 50) -> DenseResult:
        where = _range(owner, scopes, section)
        limit = _limit(limit)
        vector = _vector(vector)
        if not scopes:
            return DenseResult([], "exact")
        use_index = library and len({s.paper_id for s in scopes}) > 1
        reason = None
        if use_index and (model, len(vector)) != (HNSW_MODEL, HNSW_DIM):
            use_index, reason = False, "no_matching_index"
        with self.sessions() as db:
            # 同一快照检查是否真的少召回，不放宽账号、章节、论文或模型过滤。
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            if use_index:
                db.execute(sa.text("SET LOCAL hnsw.ef_search = 100"))
                db.execute(sa.text("SET LOCAL hnsw.iterative_scan = strict_order"))
                query = _dense_query(where, model, vector, limit, True)
                rows = db.execute(query).all()
                if len(rows) < limit:
                    more = sa.select(Content.chunk_id).where(query.whereclause).offset(len(rows)).limit(1)
                    if db.scalar(more):
                        use_index, reason = False, "insufficient_candidates"
            if not use_index:
                rows = db.execute(_dense_query(where, model, vector, limit, False)).all()
        hits = [dict(chunk_id=cid, dense_score=1.0 - distance, embedding=values)
                for cid, distance, values in rows]
        hits.sort(key=lambda item: (-item["dense_score"], item["chunk_id"]))
        return DenseResult(hits, "hnsw_preferred" if use_index else "exact", reason)
