"""本机 RAG 设置，默认不访问网络。只有启动服务的维护者能选择解析器、索引及模型服务。"""

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class RagSettings:
    grobid_url: str = ""
    embedding_url: str = ""
    embedding_model: str = "Qwen/Qwen3-Embedding-0.6B"
    tokenizer: str = ""
    reranker_url: str = ""
    max_bytes: int = 50 * 1024 * 1024

    @classmethod
    def from_env(cls):
        values = {}
        for field in ("grobid_url", "embedding_url", "embedding_model", "tokenizer",
                      "reranker_url"):
            value = os.environ.get("PAPERLENS_" + field.upper(), "").strip()
            if value:
                values[field] = value.rstrip("/") if field.endswith("_url") else value
        return cls(**values)

    def __post_init__(self):
        for address in (self.grobid_url, self.embedding_url, self.reranker_url):
            if not address:
                continue
            url = urlsplit(address)
            if (url.scheme not in {"http", "https"} or url.hostname not in {"127.0.0.1", "localhost", "::1"}
                    or url.username is not None or url.query or url.fragment or not url.port):
                raise ValueError("论文处理组件只允许本机服务，请检查协议、主机和端口")
        if self.tokenizer and not Path(self.tokenizer).is_file():
            raise ValueError("请检查 PAPERLENS_TOKENIZER 指向的 tokenizer.json 文件")
