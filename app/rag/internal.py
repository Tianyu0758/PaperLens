"""只由受信工作台客户端调用的 RAG 应用。不挂载到公开路由，拒绝浏览器 Cookie 认证。"""

import secrets
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field, StringConstraints
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from ..db.migrations import SchemaError
from app.accounts.schemas import Input
from .service import PaperService
from .store import Scope


class Search(Input):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    ingestion_id: str | None = Field(None, max_length=64)
    section_type: str | None = Field(None, min_length=1, max_length=64)
    top_k: int = Field(5, ge=1, le=20)


def internal_app(service: PaperService, secret: str) -> FastAPI:
    def owner(request: Request) -> str:
        token = request.headers.get("X-PaperLens-Service", "")
        user = request.headers.get("X-PaperLens-Owner", "")
        try:
            valid = str(UUID(user)) == user
        except ValueError:
            valid = False
        if not valid or not secrets.compare_digest(token.encode(), secret.encode()):
            raise HTTPException(403, "内部服务身份无效")
        if "user_id" in request.query_params:
            raise HTTPException(422, "不接受客户端身份参数")
        return user

    rag = FastAPI(dependencies=[Depends(owner), Depends(service.retrieval)], openapi_url=None, docs_url=None, redoc_url=None)

    @rag.exception_handler(SchemaError)
    @rag.exception_handler(SQLAlchemyError)
    async def offline(_: Request, exc: Exception):
        return JSONResponse({"detail": {"code": "paper_store_unavailable",
                             "message": "论文服务未就绪，请检查 PostgreSQL 服务与检索库迁移。"}}, status_code=503)

    @rag.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError):
        return JSONResponse({"detail": "请检查论文请求参数。"}, status_code=422)

    @rag.post("/upload")
    async def upload(request: Request, user: str = Depends(owner)):
        async with request.form(max_files=2, max_fields=8) as form:
            file = form.get("file")
            if len(form.multi_items()) != 1 or not isinstance(file, UploadFile):
                raise HTTPException(422, "仅接收一个名为 file 的 PDF 文件。")
            return await run_in_threadpool(service.upload, user, file)

    @rag.get("/papers")
    def papers(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, le=10_000_000),
               user: str = Depends(owner)):
        page = service.store.list_for(user, limit, offset)
        for item in page["items"]:
            item["can_embed"] = bool(service.processor.model)
        return page

    @rag.get("/papers/{paper}/status")
    def status(paper: str, user: str = Depends(owner)):
        return service.store.status(user, paper)

    @rag.get("/papers/{paper}/inspect")
    def inspect(paper: str, user: str = Depends(owner)):
        return service.inspect(user, paper)

    @rag.post("/papers/{paper}/reindex")
    def reindex(paper: str, user: str = Depends(owner)):
        return service.reindex(user, paper)

    @rag.post("/papers/{paper}/batches/{batch}/retry-embedding")
    def retry_embedding(paper: UUID, batch: UUID, user: str = Depends(owner)):
        return service.retry(Scope(user, str(paper), str(batch)))

    @rag.post("/papers/{paper}/batches/{batch}/activate")
    def activate(paper: UUID, batch: UUID, expected: UUID, user: str = Depends(owner)):
        return service.activate(Scope(user, str(paper), str(batch)), str(expected))

    @rag.post("/papers/{paper}/batches/{batch}/keep")
    def keep(paper: UUID, batch: UUID, expected: UUID, user: str = Depends(owner)):
        return service.keep(Scope(user, str(paper), str(batch)), str(expected))

    @rag.get("/papers/{paper}/read")
    def read(paper: str, section_id: str | None = None, chunk_id: str | None = None,
             offset: int = Query(0, ge=0), limit: int = Query(8000, ge=1, le=20000),
             ingestion_id: str | None = None, user: str = Depends(owner)):
        return service.read(user, paper, section_id=section_id, chunk_id=chunk_id,
                            ingestion_id=ingestion_id, offset=offset, limit=limit)

    @rag.post("/papers/{paper}/search")
    def search(paper: str, data: Search, user: str = Depends(owner)):
        return service.search(user, paper, **data.model_dump())

    return rag
