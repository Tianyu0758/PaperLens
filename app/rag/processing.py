"""离线按 PDF 页抽取文字，配置 Grobid 后使用原 TEI 解析器。模型服务只接收本次必要的文本。"""

import math
import re
from pathlib import Path

import httpx
from pypdf import PdfReader

from app import observability as obs
from .chunking import CharacterCodec, LocalTokenizer, build_chunks, section_key
from .settings import RagSettings
from .tei_parser import PaperMetadata, ParsedPaper, ParsedSection, parse_tei


class IngestionError(Exception):
    """消息均由后端定义，不把 PDF 内容、服务返回或内部路径传给用户。"""


class Processor:
    def __init__(self, settings: RagSettings):
        self.settings = settings
        self.codec = LocalTokenizer(settings.tokenizer) if settings.tokenizer else CharacterCodec()
        self.parser = "grobid" if settings.grobid_url else "pypdf"
        self.model = settings.embedding_model if settings.embedding_url else None
        self.http = httpx.Client(trust_env=False, timeout=90, follow_redirects=False)

    def extract(self, pdf: Path, folder: Path) -> ParsedPaper:
        if self.settings.grobid_url:
            try:
                with pdf.open("rb") as stream:
                    response = self.http.post(self.settings.grobid_url + "/api/processFulltextDocument",
                        files={"input": ("paper.pdf", stream, "application/pdf")},
                        data={"consolidateHeader": "0", "consolidateCitations": "0"})
                response.raise_for_status()
                parsed = parse_tei(response.content)
                parsed.tei = response.content
                return parsed
            except (ValueError, httpx.HTTPError):
                raise IngestionError("Grobid 解析失败，请检查本机服务和 PDF。") from None
        with pdf.open("rb") as stream:
            document = PdfReader(stream, strict=False)
            if document.is_encrypted:
                raise IngestionError("请先解除 PDF 密码保护，再上传。")
            if len(document.pages) > 500:
                raise IngestionError("轻量模式最多处理 500 页，请先拆分文档。")
            title = str(document.metadata.title or "") if document.metadata else ""
            sections = []
            for page_no, page in enumerate(document.pages, 1):
                body = page.extract_text().replace("\x00", "").strip()
                if body:
                    sections.append(ParsedSection(f"第 {page_no} 页", "page", [body], page_no))
        return ParsedPaper(PaperMetadata(title, [], None, None), sections)

    def split(self, parsed: ParsedPaper, batch: str):
        total = sum(len(p) for section in parsed.sections for p in section.paragraphs)
        if not total:
            raise IngestionError("没有提取到正文。扫描版 PDF 请先进行 OCR。")
        if total > 3_000_000:
            raise IngestionError("论文正文过长，请先拆分文档。")
        drafts = build_chunks(batch, parsed.sections, self.codec)
        chunks = [draft.as_record() for draft in drafts]
        if not chunks:
            raise IngestionError("未能生成有效切片。")
        sections = {section_key(batch, index): "\n\n".join(section.paragraphs)
                    for index, section in enumerate(parsed.sections)}
        title = re.sub(r"\s+", " ", parsed.metadata.title or "").strip()[:512]
        return title or None, chunks, sections

    def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        for index in range(0, len(texts), 32):
            batch = texts[index:index + 32]
            with obs.observe("batch", "embedding", batch_size=len(batch)):
                response = self.http.post(self.settings.embedding_url + "/v1/embeddings",
                    json={"input": batch, "model": self.model, "encoding_format": "float"})
                response.raise_for_status()
                rows = sorted(response.json()["data"], key=lambda v: v["index"])
                if [entry["index"] for entry in rows] != list(range(len(batch))):
                    raise ValueError("向量行与原始切片不匹配")
                for row in rows:
                    vector = [float(v) for v in row["embedding"]]
                    if (not vector or not any(vector) or not all(map(math.isfinite, vector))
                            or (vectors and len(vectors[0]) != len(vector))):
                        raise ValueError("向量格式错误")
                    vectors.append(vector)
        return vectors

    def rerank(self, query: str, candidates: list[dict], top_k: int):
        with obs.observe("batch", "rerank", batch_size=len(candidates)):
            response = self.http.post(self.settings.reranker_url + "/rerank", json={
                "query": query, "documents": [{"chunk_id": r["chunk_id"], "text": r["text"]} for r in candidates],
                "top_k": min(top_k, len(candidates)),
            })
            response.raise_for_status()
            by_id = {item["chunk_id"]: item for item in candidates}
            results = []
            for row in response.json()["results"]:
                candidate = by_id.pop(row["chunk_id"])
                score = float(row["score"])
                if not 0 <= score <= 1:
                    raise ValueError("无效的重排分数")
                results.append({**candidate, "score": score})
            if not 0 < len(results) <= top_k:
                raise ValueError("无效的重排结果")
        return results
