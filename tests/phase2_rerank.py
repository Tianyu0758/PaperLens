"""本地离线重排两个版本的候选集，冻结同一问题对同一切片的评分，不启动 API 服务。"""

import argparse
import hashlib
import json
import os
from collections import defaultdict
from pathlib import Path
from statistics import mean

os.environ["HF_HUB_OFFLINE"]="1"
os.environ["TRANSFORMERS_OFFLINE"]="1"
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer


def load(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def metrics(case, selected):
    relevant=set(case["relevant_chunk_ids"])
    hits=set(selected[:5])
    facts=case["facts"]
    def score(group):
        return sum(facts[i]["weight"] for i in group if hits.intersection(facts[i]["chunk_ids"])) / sum(
            facts[i]["weight"] for i in group)
    return [len(hits & relevant)/5,len(hits & relevant)/len(relevant) if relevant else None,
            max(map(score,case["alternative_fact_groups"]))]


def main(root, path, candidates, output):
    cases=load(candidates)["cases"]
    data=root/"retrieval_experiments"
    gold=load(data/"manual-evidence-v1"/"annotations_resolved.json")
    reference={}
    for folder in ("hyde-evidence-ab-v1","hyde-table-evidence-ab-v1"):
        result=load(data/folder/"rankings_k10.json")
        protocol=result["configuration"]
        reference.update(result["rows"])
    for file,expected in protocol["reranker_files"].items():
        with (path/file).open("rb") as source:
            assert hashlib.file_digest(source,"sha256").hexdigest()==expected
    chunks={}
    for p in (root/"experiments"/"expanded-20-512-180"/"papers").glob("*/chunks.jsonl"):
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            row=json.loads(line)
            chunks[row["chunk_id"]]=row["text"]
    assert len(cases)==100 and len(chunks)==531
    tok=AutoTokenizer.from_pretrained(path,local_files_only=True,padding_side="left")
    model=AutoModelForCausalLM.from_pretrained(path,torch_dtype=torch.float16,local_files_only=True,
                                              attn_implementation="sdpa").eval().to("cuda")
    def encode(s):
        return tok.encode(s,add_special_tokens=False)
    prefix=encode('<|im_start|>system\nJudge whether the Document answers the Query under the Instruct. '
                  'Reply with only "yes" or "no".<|im_end|>\n<|im_start|>user\n')
    suffix=encode("<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n")
    limit=2048-len(prefix)-len(suffix)
    choices=[encode("no")[0],encode("yes")[0]]
    scores={}
    results=[]
    groups=defaultdict(list)
    for i,case in enumerate(cases):
        qid,mode=case["qid"],case["mode"]
        query=gold[qid]["question"]
        old=reference[qid][mode]
        ranks={"old":[r["chunk_id"] for r in old["pre_rerank"]],"new":case["pre"]}
        missing=sorted({cid for seq in ranks.values() for cid in seq if (qid,cid) not in scores})
        for start in range(0,len(missing),4):
            batch=missing[start:start+4]
            tokens=[prefix+encode(f"<Instruct>: {protocol['reranker_task']}\n\n<Query>: {query}\n\n<Document>: {chunks[cid]}")[:limit]+suffix for cid in batch]
            inputs=tok.pad({"input_ids":tokens},padding=True,return_tensors="pt").to("cuda")
            with torch.inference_mode():
                logits=model(**inputs,use_cache=False,logits_to_keep=1).logits[:,-1,choices]
                yes=torch.softmax(logits.float(),dim=-1)[:,1].tolist()
            scores.update({(qid,cid):score for cid,score in zip(batch,yes,strict=True)})
        record=dict(qid=qid,group=case["group"],mode=mode)
        for name,seq in ranks.items():
            ranked=sorted(seq,key=lambda cid:(-scores[qid,cid],cid))
            record[name]=ranked[:5]
            groups[case["group"],mode,name].append(metrics(gold[qid],ranked))
        record["old_match"]=record["old"]==[r["chunk_id"] for r in old["final"][:5]]
        results.append(record)
        if i%20==0:
            print(i+1,"/ 100",flush=True)
    summary={"-".join(key):[round(mean(v for v in col if v is not None),6) for col in zip(*values)] for key,values in groups.items()}
    report=dict(summary=summary,old_match=sum(r["old_match"] for r in results),scored=len(scores),cases=results)
    with output.open("x",encoding="utf8") as target:
        json.dump(report,target,indent=2)
    print(summary,report["old_match"],len(scores))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    for arg in ("dataset","weights","candidates","result"):
        parser.add_argument(arg,type=Path)
    args=parser.parse_args()
    main(args.dataset,args.weights,args.candidates,args.result)
