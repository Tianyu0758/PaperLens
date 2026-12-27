"""跨会话只授权用户选中的文件和版本，读取时仍由任务快照限制论文批次。"""

import json

from fastapi import HTTPException
from pydantic import Field

from app.accounts.schemas import Input
from app.tasks.states import BLOCKING
from app.chat.chat_schema import Identifier
from app.chat.chat_store import session
from app.files.artifacts import missing, public


class Permission(Input):
    artifact_id: Identifier
    revision: int = Field(ge=1)
    context_epoch: int = Field(ge=1)
    scope_revision: int = Field(ge=1)
    allow: bool


def dependencies(files, row):
    if row["dependencies_json"] is not None:
        return json.loads(row["dependencies_json"])
    if row["kind"] != "plan":
        return []
    _, raw = files._read(row["user_id"], row["artifact_id"], None, "plan")
    return [{"artifact_id": s["image_artifact_id"], "page": i}
            for i, s in enumerate(json.loads(raw)["slides"], 1) if s.get("image_artifact_id")]


def reason(chat, row, allowed):
    refs = json.loads(row["sources_json"] or "[]")
    if not refs or any(allowed.get(s["paper_id"]) != s["ingestion_id"] for s in refs):
        return "请先恢复相应论文范围，并核对入库版本。"
    if chat["source_deleted_at"]:
        return "对话已只读。"
    return ""


def imports(trash, owner, sid, change=None, offset=0):
    """同一事务复核会话、账号、来源和授权，防止旧页面给新模型自动授权。"""
    with trash.transaction(write=change is not None) as db:
        chat = session(db, owner, sid)
        epoch = chat["context_epoch"]
        grants = {g["id"]: g for g in json.loads(chat["imports_json"]) if g["epoch"] == epoch}
        selected = set(json.loads(chat["selected_paper_ids_json"]))
        allowed = {r[0]: r[1] for r in db.execute("""SELECT paper_id,active_ingestion_id FROM library.papers
                   WHERE user_id=? AND status='ready'""", (owner,)) if not selected or r[0] in selected}
        query = """SELECT a.*,r.status AS run_status FROM artifacts a JOIN runs r ON r.run_id=a.run_id
                   AND r.session_id=a.session_id WHERE a.user_id=? AND a.session_id<>?
                   AND a.status='available' AND r.status='completed' AND a.kind<>'screenshot'"""
        if change:
            if (epoch, chat["scope_revision"]) != (change.context_epoch, change.scope_revision):
                raise HTTPException(409, "模型或范围已变更，请重新打开。")
            if db.execute(f"""SELECT 1 FROM runs WHERE session_id=? AND status IN {BLOCKING}
                          UNION ALL SELECT 1 FROM model_switches WHERE session_id=?
                          AND status IN ('generating','ready') AND expires_at>?""",
                          (sid, sid, trash.store.now())).fetchone():
                raise HTTPException(409, "请先结束当前任务或模型切换。")
            ident = change.artifact_id
            if change.allow:
                # 授权不改变目标对话的论文范围。
                row = db.execute(query+" AND a.artifact_id=? AND a.revision=?",
                                 (owner,sid,ident,change.revision)).fetchone()
                if not row:
                    raise missing()
                problem = reason(chat, row, allowed)
                if problem:
                    raise HTTPException(409, problem)
                grants[ident] = {"id":ident, "epoch":epoch, "revision":change.revision}
            else:
                grants.pop(ident, None)
            db.execute("UPDATE sessions SET imports_json=? WHERE session_id=? AND user_id=?",
                       (json.dumps(list(grants.values())), sid, owner))
            return {"authorized": change.allow}
        result = []
        for row in db.execute(query+" ORDER BY a.rowid DESC LIMIT 41 OFFSET ?", (owner,sid,offset)):
            try:
                deps = dependencies(trash.files, row)
                missing_pages = [d["page"] for d in deps if d["artifact_id"] not in grants or
                                 not db.execute("""SELECT 1 FROM artifacts WHERE artifact_id=? AND user_id=?
                                    AND status='available'""", (d["artifact_id"],owner)).fetchone()]
            except (HTTPException, KeyError, ValueError):
                missing_pages = None
            names = [r[0] for r in db.execute("""SELECT title FROM library.papers WHERE user_id=?
                        AND paper_id IN (SELECT json_extract(value,'$.paper_id') FROM json_each(?))""",
                        (owner, row["sources_json"] or '[]'))]
            result.append(dict(public(row), authorized=row["artifact_id"] in grants,
                               papers=names, missing_pages=missing_pages, reason=reason(chat,row,allowed)))
        return {"items":result[:40], "more":len(result)>40, "context_epoch":epoch,
                "scope_revision":chat["scope_revision"]}
