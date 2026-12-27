"""回收站的私有 HTTP 接口。所有者来自服务器登录态，列表和操作只接受明确指定的项目。"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import Field, model_validator

from app.accounts.auth import AuthError
from app.chat.chat_schema import Identifier
from app.accounts.schemas import Input


class Move(Input):
    request_id: Identifier
    preview_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    session_ids: list[Identifier]
    artifact_ids: list[Identifier]

    @model_validator(mode="after")
    def distinct(self):
        for values in (self.session_ids, self.artifact_ids):
            if len(values) != len(set(values)):
                raise ValueError("重复选择")
        return self


class Selection(Input):
    request_id: Identifier
    trash_ids: list[Identifier] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def distinct(self):
        if len(self.trash_ids) != len(set(self.trash_ids)):
            raise ValueError("重复选择")
        return self


class Purge(Selection):
    confirm: Literal[True]


def trash_router(service):
    router = APIRouter()

    def owner(request: Request):
        uid = request.app.state.auth.current(request.cookies.get("pl_session"), touch=True).account.user_id
        if request.headers.get("X-PaperLens-Account", uid) != uid:
            raise AuthError(401, "登录账号已切换，请重新打开回收站。")
        return uid

    def add_routes(prefix, kind):
        @router.get(prefix + "/{ident}/deletion-preview")
        def preview(ident: str, uid: str = Depends(owner)):
            return service.preview(uid, kind, ident)

        @router.post(prefix + "/{ident}/deletions")
        def move(ident: str, data: Move, uid: str = Depends(owner)):
            return service.move(uid, kind, ident, data.request_id, data.preview_version,
                                data.session_ids, data.artifact_ids)

        if kind != "paper":
            @router.delete(prefix + "/{ident}")
            def single(ident: str, idempotency_key: Annotated[Identifier, Header()], uid: str = Depends(owner)):
                return service.move(uid, kind, ident, idempotency_key, None)

    add_routes("/papers", "paper")
    add_routes("/sessions", "session")
    add_routes("/artifacts", "artifact")

    @router.get("/deletions/{ident}")
    def detail(ident: str, uid: str = Depends(owner)):
        return service.detail(uid, ident)

    @router.get("/trash")
    def listing(uid: str = Depends(owner), limit: int = Query(100, ge=1, le=200),
                offset: int = Query(0, ge=0, le=10000000)):
        return service.listing(uid, offset, limit)

    @router.post("/trash/restore")
    def restore(data: Selection, uid: str = Depends(owner)):
        return service.change(uid, data.trash_ids, data.request_id, False)

    @router.post("/trash/purge")
    def purge(data: Purge, uid: str = Depends(owner)):
        return service.change(uid, data.trash_ids, data.request_id, True)

    return router
