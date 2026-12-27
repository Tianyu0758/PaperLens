"""工作台到 RAG 的唯一入口。每次从登录取得身份，重建请求，禁止透传浏览器身份头与 Cookie。"""

import secrets
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.formparsers import MultiPartException

from app.rag.internal import Search, internal_app
from app.rag.service import PaperService
from app.rag.store import missing


class RagClient:
    """单机版使用独立的内存 ASGI 通道。RAG 不监听额外端口，内部凭证每次启动随机生成。"""

    def __init__(self, service: PaperService):
        self.service = service
        self._secret = secrets.token_urlsafe(32)
        self.internal = internal_app(service, self._secret)

    async def call(self, request: Request, path: str, *, payload=None, upload=False, touch=True):
        auth = request.app.state.auth
        session = request.cookies.get("pl_session")
        identity = await run_in_threadpool(auth.current, session, touch=touch)
        owner = identity.account.user_id
        expected = request.headers.get("X-PaperLens-Account")
        if expected is not None and expected != owner:
            raise HTTPException(401, "账号已切换，请重新打开论文库。")
        headers = {"X-PaperLens-Service": self._secret, "X-PaperLens-Owner": owner}
        kwargs = {}
        if upload:
            content_type = request.headers.get("content-type", "")
            if not content_type.lower().startswith("multipart/form-data"):
                raise HTTPException(415, "请使用 PDF 上传表单。")
            maximum = self.service.settings.max_bytes + 65536
            size = request.headers.get("content-length")
            if size and (not size.isdecimal() or len(size) > 12 or int(size) > maximum):
                raise HTTPException(413, "上传内容过大。")

            async def bounded():
                total = 0
                async for block in request.stream():
                    total += len(block)
                    if total > maximum:
                        raise MultiPartException("上传内容过大。")
                    yield block

            headers["Content-Type"] = content_type
            kwargs["content"] = bounded()
        elif payload is not None:
            kwargs["json"] = payload

        result = await self._send(request.method, path, headers, params=request.query_params.multi_items(), **kwargs)
        await run_in_threadpool(auth.current, session)
        return result

    async def for_task(self, owner: str, paper_id: str, query=None, ingestion_id=None, top_k=5):
        """使用后端确认的归属查论文状态和证据。"""
        headers = {"X-PaperLens-Service": self._secret, "X-PaperLens-Owner": owner}
        if query is None:
            return await self._send("GET", target(paper_id, "status"), headers)
        data = Search(query=query, ingestion_id=ingestion_id, top_k=top_k)
        return await self._send("POST", target(paper_id, "search"), headers, json=data.model_dump())

    async def paper_text(self, job: dict, selector: dict | None = None):
        """查看绑定论文的结构，或按已知位置阅读。工具不能选择所有者、论文或入库版本。"""
        headers = {"X-PaperLens-Service": self._secret, "X-PaperLens-Owner": job["user_id"]}
        if selector is None:
            result = await self._send("GET", target(job["paper_id"], "inspect"), headers)
        else:
            result = await self._send("GET", target(job["paper_id"], "read"), headers,
                                      params={**selector, "ingestion_id": job["ingestion_id"]})
        if result["ingestion_id"] != job["ingestion_id"]:
            raise HTTPException(409, "论文版本已变化")
        return result

    async def _send(self, method, path, headers, **kwargs):
        transport = httpx.ASGITransport(app=self.internal, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://rag.internal",
                                     trust_env=False) as client:
            response = await client.request(method, path, headers=headers, **kwargs)
        if response.status_code == 503 and response.headers.get("content-type", "").startswith("application/json"):
            detail = response.json().get("detail")
            if isinstance(detail, dict) and detail.get("code") == "paper_store_unavailable":
                raise HTTPException(503, detail)
        if response.status_code == 507:
            raise HTTPException(507, response.json()["detail"])
        if response.status_code >= 500 or response.status_code == 403:
            raise HTTPException(503, "论文服务暂时不可用，请检查本机服务和索引。")
        if response.status_code == 400:
            raise HTTPException(400, "上传表单无效或超出大小限制。")
        if not response.is_success:
            raise HTTPException(response.status_code, response.json()["detail"])
        return response.json()


def target(paper_id: str, operation: str):
    try:
        if str(UUID(paper_id)) != paper_id:
            raise missing()
    except ValueError:
        raise missing() from None
    return f"/papers/{paper_id}/{operation}"


def paper_router(client: RagClient) -> APIRouter:
    router = APIRouter(prefix="/papers")

    @router.post("/upload", status_code=202)
    async def upload(request: Request):
        return await client.call(request, "/upload", upload=True)

    @router.get("")
    async def papers(request: Request, response: Response):
        # 这两个读取接口也会在后台入库完成后自动调用，不能替用户延长登录。
        result = await client.call(request, "/papers", touch=False)
        response.headers["X-Total-Count"] = str(result["total"])
        return result["items"]

    @router.get("/{paper_id}/status")
    async def status(paper_id: str, request: Request):
        return await client.call(request, target(paper_id, "status"), touch=False)

    @router.get("/{paper_id}/inspect")
    async def inspect(paper_id: str, request: Request):
        return await client.call(request, target(paper_id, "inspect"), touch=False)

    @router.get("/{paper_id}/read")
    async def read(paper_id: str, request: Request):
        return await client.call(request, target(paper_id, "read"))

    @router.post("/{paper_id}/search")
    async def search(paper_id: str, data: Search, request: Request):
        return await client.call(request, target(paper_id, "search"), payload=data.model_dump())

    @router.post("/{paper_id}/reindex", status_code=202)
    async def reindex(paper_id: str, request: Request):
        if await request.body() not in (b"", b"{}"):
            raise HTTPException(422, "重新入库不接收额外参数。")
        return await client.call(request, target(paper_id, "reindex"))

    @router.post("/{paper_id}/batches/{batch}/retry-embedding", status_code=202)
    async def retry_embedding(paper_id: str, batch: UUID, request: Request):
        return await client.call(request, target(paper_id, f"batches/{batch}/retry-embedding"))

    @router.post("/{paper_id}/batches/{batch}/activate")
    async def activate(paper_id: str, batch: UUID, request: Request):
        return await client.call(request, target(paper_id, f"batches/{batch}/activate"))

    @router.post("/{paper_id}/batches/{batch}/keep")
    async def keep(paper_id: str, batch: UUID, request: Request):
        return await client.call(request, target(paper_id, f"batches/{batch}/keep"))

    return router
