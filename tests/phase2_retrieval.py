"""离线重放 QASPER 的固定切片和向量，使用一次性 PostgreSQL 和内存 Qdrant；不调用外部模型。"""

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import NAMESPACE_URL, uuid5

import numpy as np
from qdrant_client import QdrantClient, models

from app.db.models.retrieval import HNSW_MODEL, HNSW_INDEX
from app.db.postgres import prepare_retrieval
from app.rag.ranking import reciprocal_rank_fusion, deduplicate_by_similarity
from app.rag.retrieval_store import RetrievalStore, _dense_query, _range
from app.rag.store import Scope
from tests.pg_fixture import temporary_postgres
from tests.reference_bm25 import build_bm25, sparse_search
from tests.test_retrieval_postgres import _plan


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def uid(key):
    return str(uuid5(NAMESPACE_URL, "paperlens-2e/"+key))


def ids(rows):
    return [r["chunk_id"] for r in rows]


def metric(gold, ranked, k=5):
    got = set(ranked[:k])
    valid = set(gold["relevant_chunk_ids"])
    facts = gold["facts"]
    def recall(group):
        return sum(facts[i]["weight"] for i in group if got.intersection(facts[i]["chunk_ids"])) / sum(
            facts[i]["weight"] for i in group)
    return [len(valid & got)/k, len(valid & got)/len(valid) if valid else None,
            max(map(recall, gold["alternative_fact_groups"]))]


def measure(root, pg, scratch, client):
    exp = root/"experiments"/"expanded-20-512-180"
    runs = root/"retrieval_experiments"
    gold = load(runs/"manual-evidence-v1"/"annotations_resolved.json")
    model = load(exp/"run.json")["model"]
    assert model["name"] == HNSW_MODEL and model["dimension"] == 1024
    fingerprint = hashlib.sha256(json.dumps({"files":model["file_sha256"],"dtype":model["dtype"],
        "pooling":"last-token-l2-no-instruction-v1"},sort_keys=True).encode()).hexdigest()
    cache = root/"cache"/"embeddings"/fingerprint
    rows, hyde = {}, {}
    for run in ("hyde-evidence-ab-v1", "hyde-table-evidence-ab-v1"):
        rows.update(load(runs/run/"rankings_k10.json")["rows"])
        hyde.update(load(runs/run/"hyde_generated.json")["outputs"])
    assert rows.keys() == gold.keys() and len(rows)==50
    store = RetrievalStore(pg)
    owner = uid("reader")
    client.create_collection("chunks",vectors_config=models.VectorParams(size=1024,distance=models.Distance.COSINE))
    scopes, corpus = {}, {}
    for doc in sorted((exp/"papers").iterdir()):
        pid = doc.name
        scope = scopes[pid] = Scope(owner,uid(pid),uid(pid+"/batch"))
        chunks = [json.loads(line) for line in (doc/"chunks.jsonl").read_text(encoding="utf-8-sig").splitlines()]
        with np.load(doc/"chunk_embeddings.npz",allow_pickle=False) as f:
            assert f["chunk_ids"].tolist() == ids(chunks)
            vecs = f["vectors"].tolist()
        store.write_batch(owner,scope,chunks,model=HNSW_MODEL,vectors=vecs)
        corpus[pid] = chunks
        client.upsert("chunks",points=[models.PointStruct(id=row["chunk_id"],vector=v,payload={"paper":pid})
            for row,v in zip(chunks,vecs,strict=True)])
        (scratch/pid).mkdir()
        build_bm25(scratch/pid,scope,chunks)
    all_ids = {c["chunk_id"] for group in corpus.values() for c in group}
    assert len(all_ids)==531 and len(scopes)==20
    # 第二个账号写入同内容、独立 ID，验证全库不会越过账号边界。
    with pg.begin() as db:
        db.exec_driver_sql("""INSERT INTO paperlens_retrieval.chunk_contents
            (user_id,paper_id,ingestion_id,chunk_id,section_type,text,token_count,embedding_model,embedding_dim,embedding)
            SELECT %s,paper_id,ingestion_id,gen_random_uuid(),section_type,text,token_count,embedding_model,embedding_dim,embedding
            FROM paperlens_retrieval.chunk_contents WHERE user_id=%s""",(uid("other"),owner))
        db.exec_driver_sql("ANALYZE paperlens_retrieval.chunk_contents")
    times = defaultdict(list)
    def timed(name,call):
        start=perf_counter()
        result=call()
        times[name].append((perf_counter()-start)*1000)
        return result

    findings, samples, plans = [],defaultdict(list),{}
    library=list(scopes.values())
    for qid,row in rows.items():
        pid,q=row["paper_id"],row["question"]
        assert (pid,q)==(gold[qid]["paper_id"],gold[qid]["question"])
        scope=scopes[pid]
        local=set(ids(corpus[pid]))
        sparse=timed("sparse",lambda:store.sparse(owner,[scope],q))
        reference=sparse_search(scratch/pid,scope,q,local)
        assert ids(sparse)==ids(reference) and all(abs(x["bm25_score"]-y["bm25_score"])<1e-8
            for x,y in zip(sparse,reference,strict=True))
        for mode,query in [("off",q),("on",hyde[qid]["hypothetical"])]:
            v=np.load(cache/(hashlib.sha256(query.encode()).hexdigest()+".npy"),allow_pickle=False).tolist()
            dense=timed("single_exact",lambda:store.dense(owner,[scope],HNSW_MODEL,v)).hits
            qt=timed("qdrant_memory",lambda:client.query_points("chunks",query=v,limit=50,
                query_filter=models.Filter(must=[models.FieldCondition(key="paper",match=models.MatchValue(value=pid))])).points)
            pre=ids(deduplicate_by_similarity(reciprocal_rank_fusion([dense,sparse],limit=20)))
            old=row[mode]
            finding=dict(qid=qid,pre=pre,mode=mode,group=gold[qid]["cohort"],qdrant=ids(dense)==[p.id for p in qt],
                         old_dense=ids(dense)==ids(old["dense"]),old_sparse=ids(sparse)==ids(old["sparse"]),
                         pre_order=pre==ids(old["pre_rerank"]),pre_set=set(pre)==set(ids(old["pre_rerank"])))
            assert set(pre)<=local
            for label,ranking in [("old_pre",ids(old["pre_rerank"])),("new_pre",pre),("old_final",ids(old["final"]))]:
                samples[(finding["group"],mode,label)].append(metric(gold[qid],ranking))
            if mode=="off":
                section=Counter(c["section_type"] for c in corpus[pid]).most_common(1)[0][0]
                sec=timed("single_section",lambda:store.dense(owner,[scope],HNSW_MODEL,v,section=section)).hits
                assert set(ids(sec))<={c["chunk_id"] for c in corpus[pid] if c["section_type"]==section}
                exact=timed("library_exact",lambda:store.dense(owner,library,HNSW_MODEL,v)).hits
                ann=timed("library_preferred",lambda:store.dense(owner,library,HNSW_MODEL,v,library=True))
                assert set(ids(ann.hits))<=all_ids and set(ids(exact))<=all_ids
                with pg.begin() as db:
                    db.exec_driver_sql("SET LOCAL hnsw.ef_search=100")
                    db.exec_driver_sql("SET LOCAL hnsw.iterative_scan=strict_order")
                    raw=_dense_query(_range(owner,library),HNSW_MODEL,v,50,True)
                    if not plans:
                        plans["preferred"]=_plan(db,raw)
                        plans["exact"]=_plan(db,_dense_query(_range(owner,library),HNSW_MODEL,v,50,False))
                        plans["hnsw_used"]=HNSW_INDEX in plans["preferred"]
                    before=db.execute(raw).all()
                    # 单独进行索引诊断，不改变正常连接的计划。确认执行计划后才给出 HNSW 召回率。
                    db.exec_driver_sql("SET LOCAL enable_sort=off")
                    if "diagnostic" not in plans:
                        plans["diagnostic"]=_plan(db,raw)
                    forced=db.execute(raw).all()
                assert {r[0] for r in before}<=all_ids
                assert {r[0] for r in forced}<=all_ids
                expected=set(ids(exact)[:10])
                if HNSW_INDEX in plans["diagnostic"]:
                    finding["diagnostic10"]=len(expected & {r[0] for r in forced[:10]})/10
                    finding["diagnostic_count"]=len(forced)
                finding.update(fallback=ann.fallback,raw_count=len(before),
                    tie=abs(exact[9]["dense_score"]-exact[10]["dense_score"])<1e-10,
                    raw10=len(expected & {r[0] for r in before[:10]})/10,
                    actual10=len(expected & set(ids(ann.hits)[:10]))/10)
            findings.append(finding)
    def average(v):
        return round(float(np.mean(v)),6) if v else None
    full=[r for r in findings if "actual10" in r]
    return dict(papers=len(scopes),chunks=len(all_ids),input_fingerprint=fingerprint,plans=plans,
        matches={k:sum(r[k] for r in findings) for k in ["qdrant","old_dense","old_sparse","pre_order","pre_set"]},
        fallback=sum(bool(r["fallback"]) for r in full),short=sum(r["raw_count"]<50 for r in full),
        ties=sum(r["tie"] for r in full),recall10={k:average([r[k] for r in full if not r["tie"]]) for k in ("raw10","actual10")},
        diagnostic10=average([r["diagnostic10"] for r in full if "diagnostic10" in r and not r["tie"]]),
        latency_ms={k:[round(float(v),3) for v in np.percentile(values,[50,95])] for k,values in times.items()},
        metrics={"-".join(key):[average([a for a in col if a is not None]) for col in zip(*values)] for key,values in samples.items()},
        cases=findings)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data",type=Path)
    parser.add_argument("result",type=Path)
    args=parser.parse_args()
    with temporary_postgres() as engine, TemporaryDirectory() as tmp, closing(QdrantClient(":memory:")) as qdrant:
        prepare_retrieval(engine)
        report=measure(args.data,engine,Path(tmp),qdrant)
    with args.result.open("x",encoding="utf8") as target:
        json.dump(report,target,indent=2)
    print(json.dumps({k:v for k,v in report.items() if k!="cases"},ensure_ascii=False))
