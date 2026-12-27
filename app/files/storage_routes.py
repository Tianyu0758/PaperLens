"""私有存储管理接口，身份取自 Session，只有管理员可以修改其他账号的上限。"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import Field

from app.accounts.schemas import Input, Username
from app.chat.chat_schema import Identifier
from app.files.dependencies import Permission, imports
from app.files.lifecycle import clear, pin
from app.files.storage import DEFAULT_QUOTA


class Quota(Input):
    quota_bytes: int | None = Field(gt=0, le=2**53-1, description="按字节设置，null 恢复默认值")


class Cache(Input):
    ids: list[Identifier]


def storage_router(trash, current):
    router = APIRouter()
    space = trash.files.space
    store = trash.store

    def account(request: Request, identity=Depends(current)):
        user = identity.account
        if request.headers.get("X-PaperLens-Account", user.user_id) != user.user_id:
            raise HTTPException(401, "账号已切换，请刷新页面。")
        return user

    def admin(user=Depends(account)):
        if user.role != "admin":
            raise HTTPException(403, "仅限管理员。")
        return user

    @router.get("/storage")
    def usage(user=Depends(account)):
        owner = user.user_id
        with space.lock(owner), store.db.connection() as db:
            ids = [r[0] for r in db.execute("""SELECT artifact_id FROM artifacts WHERE user_id=?
                    AND kind='screenshot' AND layout=2 AND status='available' AND expires_at IS NOT NULL
                    ORDER BY artifact_id""", (owner,))]
            return dict(space.usage(owner), cache_ids=ids)

    @router.post("/storage/clear-cache")
    def remove(data: Cache, user=Depends(account)):
        return clear(trash, user.user_id, expired_only=False, expected=data.ids)

    @router.post("/artifacts/{ident}/pin", status_code=201)
    def save(ident: str, user=Depends(account)):
        return pin(trash, user.user_id, ident)

    @router.get("/sessions/{sid}/imports")
    def list_choices(sid: str, offset: int = Query(0, ge=0, le=10_000_000), user=Depends(account)):
        return imports(trash, user.user_id, sid, offset=offset)

    @router.put("/sessions/{sid}/imports")
    def change(sid: str, data: Permission, user=Depends(account)):
        return imports(trash, user.user_id, sid, data)

    @router.put("/admin/storage/{username}")
    def adjust(username: Username, data: Quota, user=Depends(admin)):
        with store.db.connection() as db:
            target = db.execute("SELECT user_id FROM users WHERE username_key=?", (username.lower(),)).fetchone()
        if not target:
            raise HTTPException(404, "用户不存在。")
        limit = data.quota_bytes or DEFAULT_QUOTA
        with space.lock(target[0]), store.db.connection(write=True) as db:
            if not db.execute("SELECT 1 FROM users WHERE user_id=? AND role='admin' AND status='active'",
                              (user.user_id,)).fetchone():
                raise HTTPException(403, "管理员权限已变化。")
            db.execute("UPDATE users SET quota_bytes=? WHERE user_id=?", (limit, target[0]))
        return {"username":username,"quota_bytes":limit}

    return router
