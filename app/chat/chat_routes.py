"""论文对话与任务的私有接口。进度流按账号核验，断线后只回放游标之后的事件。"""

import asyncio
import json
import time

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from app.accounts.auth import AuthError
from app.chat.chat_schema import Attempt, ChangeScope, NewSession, Question, Rename
from app.chat.run_scope import check_selection
from app.chat.chat_service import ChatService
from app.chat.model_switches import switch_router


def chat_router(service: ChatService, switches):
    router = APIRouter()
    store = service.store

    def owner(request: Request):
        user = request.app.state.auth.current(request.cookies.get("pl_session"), touch=request.method != "GET")
        uid = user.account.user_id
        expected = request.headers.get("X-PaperLens-Account")
        if expected is not None and expected != uid:
            raise AuthError(401, "账号已切换，请重新打开对话。")
        return uid

    @router.post("/sessions", status_code=201)
    async def create(data: NewSession, uid: str = Depends(owner)):
        selection = data.selection()
        if selection.single:
            await service.paper(uid, selection.single)
        await asyncio.to_thread(check_selection, service.rag.service, uid, selection)
        return await asyncio.to_thread(store.create, uid, selection, data.title)

    @router.put("/sessions/{sid}/scope")
    def change_scope(sid: str, data: ChangeScope, uid: str = Depends(owner)):
        store.get(uid, sid)
        check_selection(service.rag.service, uid, data)
        return store.change_scope(uid, sid, data)

    @router.get("/sessions")
    def sessions(uid: str = Depends(owner), paper_id: str | None = None,
                 limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0, le=10_000_000)):
        return store.sessions(uid, paper_id, limit, offset)

    @router.get("/sessions/{sid}")
    def get(sid: str, uid: str = Depends(owner)):
        return store.get(uid, sid)

    @router.patch("/sessions/{sid}")
    def rename(sid: str, data: Rename, uid: str = Depends(owner)):
        return store.rename(uid, sid, data.title)

    @router.get("/sessions/{sid}/messages")
    def messages(sid: str, uid: str = Depends(owner), before_turn: int | None = Query(None, ge=1, le=2**63-1),
                 limit: int = Query(50, ge=1, le=100)):
        return store.messages(uid, sid, before_turn, limit)

    @router.get("/sessions/{sid}/runs")
    def runs(sid: str, uid: str = Depends(owner), limit: int = Query(50, ge=1, le=100),
             offset: int = Query(0, ge=0, le=10_000_000)):
        return store.runs(uid, sid, limit, offset)

    @router.post("/sessions/{sid}/runs", status_code=202)
    async def submit(sid: str, data: Question, uid: str = Depends(owner)):
        return await service.submit(uid, sid, data)

    @router.post("/runs/{rid}/retry", status_code=202)
    async def retry(rid: str, data: Attempt, uid: str = Depends(owner)):
        return await service.submit(uid, None, data, retry=rid)

    @router.post("/runs/{rid}/cancel")
    async def cancel(rid: str, uid: str = Depends(owner)):
        await asyncio.to_thread(store.cancel, uid, rid)
        service.queue_changed.set()
        return await asyncio.to_thread(store.detail, uid, rid)

    @router.post("/runs/{rid}/resolve")
    async def resolve(rid: str, uid: str = Depends(owner)):
        """明确结束待确认尝试，不重新调用模型。"""
        await asyncio.to_thread(store.resolve, uid, rid)
        service.queue_changed.set()
        return await asyncio.to_thread(store.detail, uid, rid)

    @router.post("/runs/{rid}/cancel-wait")
    async def cancel_wait(rid: str, uid: str = Depends(owner)):
        await asyncio.to_thread(store.cancel_waiter, uid, rid)
        service.queue_changed.set()
        return await asyncio.to_thread(store.detail, uid, rid)

    @router.get("/runs/{rid}")
    def detail(rid: str, uid: str = Depends(owner)):
        return store.detail(uid, rid)

    @router.get("/runs/{rid}/events")
    async def events(rid: str, request: Request, uid: str = Depends(owner)):
        # 先判断归属再处理游标，避免通过错误差异泄露他人的任务。
        info = await asyncio.to_thread(store.detail, uid, rid)
        ids = [request.query_params.get("after", "0"), request.headers.get("last-event-id", "0")]
        if any(not s.isascii() or not s.isdigit() or len(s) > 19 for s in ids):
            raise HTTPException(400, "事件游标格式有误。")
        start = max(map(int, ids))
        if start > info["last_event_seq"]:
            raise HTTPException(400, "事件游标超过任务进度。")
        if info["finished_at"] and start == info["last_event_seq"]:
            return Response(status_code=204)

        async def stream():
            cursor = start
            heartbeat = time.monotonic()
            while not await request.is_disconnected():
                try:
                    batch, terminal = await asyncio.to_thread(store.events, uid, rid, cursor)
                    if batch or terminal or time.monotonic() - heartbeat >= 10:
                        if await asyncio.to_thread(owner, request) != uid:
                            return
                        heartbeat = time.monotonic()
                        if not batch and not terminal:
                            yield ": keep-alive\n\n"
                except (AuthError, HTTPException):
                    return
                for item in batch:
                    cursor = item["seq"]
                    payload = json.dumps(item, ensure_ascii=False)
                    yield f"id: {cursor}\nevent: {item['event']}\ndata: {payload}\n\n"
                if terminal and len(batch) < 50:
                    return
                if not batch:
                    await asyncio.sleep(0.35)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    router.include_router(switch_router(switches, owner))
    return router
