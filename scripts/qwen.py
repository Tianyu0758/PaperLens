"""可选的本机 Qwen3 检索服务。仅打开本地权重，串行推理，避免多个 Worker 同时占满内存。"""

import os
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

MODEL = "Qwen/Qwen3-Embedding-0.6B"


class Embed(BaseModel):
    model: str
    input: list[str] = Field(min_length=1, max_length=32)


class Document(BaseModel):
    chunk_id: str
    text: str


class Rerank(BaseModel):
    query: str
    documents: list[Document] = Field(min_length=1, max_length=50)
    top_k: int = Field(ge=1, le=50)


def create_models(directory):
    import torch
    from transformers import AutoModel, AutoModelForCausalLM, AutoTokenizer

    torch.set_num_threads(min(6, os.cpu_count() or 1))
    root = Path(directory)
    lock = Lock()
    service = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    embed_dir = root / MODEL.split("/")[-1]
    rank_dir = root / "Qwen3-Reranker-0.6B"
    tokenizer = AutoTokenizer.from_pretrained(embed_dir, local_files_only=True, padding_side="left")
    embedder = AutoModel.from_pretrained(embed_dir, local_files_only=True, use_safetensors=True).eval()
    rank_tokens = AutoTokenizer.from_pretrained(rank_dir, local_files_only=True)
    ranker = AutoModelForCausalLM.from_pretrained(rank_dir, local_files_only=True, use_safetensors=True).eval()

    # 沿用项目的 Qwen3 判分格式，出处见 THIRD_PARTY_NOTICES.md。截断正文时保留回答前缀。
    def encode(text):
        return rank_tokens.encode(text, add_special_tokens=False)

    prefix = encode('<|im_start|>system\nJudge whether the Document answers the Query under the Instruct. '
                    'Reply with only "yes" or "no".<|im_end|>\n<|im_start|>user\n')
    suffix = encode("<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n")
    labels = [encode("no")[0], encode("yes")[0]]

    @service.get("/health")
    def health():
        return {"status": "ok", "model": MODEL, "device": "cpu"}

    @service.post("/v1/embeddings")
    def embed(payload: Embed):
        if payload.model != MODEL:
            raise HTTPException(400, "模型名与本地权重不一致")
        rows = []
        with lock, torch.inference_mode():
            for i in range(0, len(payload.input), 4):
                batch = tokenizer(payload.input[i:i+4], padding=True, truncation=True,
                                  max_length=4096, return_tensors="pt")
                # 左侧补齐时，最后一个位置始终是文本最后一个 token。
                pooled = embedder(**batch).last_hidden_state[:, -1, :]
                vectors = torch.nn.functional.normalize(pooled, dim=-1).tolist()
                rows.extend({"index": i + j, "embedding": v} for j, v in enumerate(vectors))
        return {"model": MODEL, "data": rows}

    @service.post("/rerank")
    def rerank(payload: Rerank):
        scores = []
        with lock, torch.inference_mode():
            for doc in payload.documents:
                body = encode("<Instruct>: Given an academic search query, retrieve relevant passages that "
                              f"answer the query.\n\n<Query>: {payload.query}\n\n<Document>: {doc.text}")
                ids = prefix + body[:2048-len(prefix)-len(suffix)] + suffix
                logits = ranker(input_ids=torch.tensor([ids]), use_cache=False, logits_to_keep=1).logits
                score = logits[0, -1, labels].softmax(dim=0)[1].item()
                scores.append({"chunk_id": doc.chunk_id, "score": score})
        scores.sort(key=lambda row: row["score"], reverse=True)
        return {"results": scores[:payload.top_k]}

    return service
