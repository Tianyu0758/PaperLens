"""截图缓存与正式成果分开管理。清理和另存使用同一账号锁，失败后可安全重试。"""

import hashlib
import logging
import re
from uuid import uuid4

from fastapi import HTTPException

from app.files.artifacts import missing
from app.files.paths import artifact, files_under, private

log = logging.getLogger(__name__)


def pin(trash, owner, ident):
    files = trash.files
    with trash.lock, files.space.lock(owner):
        info, raw = files.read(owner, ident, kind="screenshot")
        if not info["expires_at"]:
            raise HTTPException(409, "该图片已是长期成果。")
        key, digest = str(uuid4()), hashlib.sha256(raw).hexdigest()
        with files.space.reserve(owner, len(raw), [(key, "chart", digest)]) as journal:
            files.space.publish(artifact(files.storage, owner, key, "chart"), raw, digest)
            with files.store.db.connection(write=True) as db:
                now = files.store.now()
                result = db.execute("""INSERT INTO artifacts(artifact_id,user_id,session_id,run_id,paper_id,
                    ingestion_id,context_epoch,kind,filename,media_type,size_bytes,sha256,revision,
                    created_at,sources_json,dependencies_json,layout)
                    SELECT ?,user_id,session_id,run_id,paper_id,ingestion_id,context_epoch,'chart',?,
                    media_type,size_bytes,sha256,1,?,sources_json,'[]',2 FROM artifacts
                    WHERE user_id=? AND artifact_id=? AND status='available' AND expires_at>?""",
                    (key,"saved-"+key[:8]+".png",now,owner,ident,now))
                if result.rowcount != 1:
                    raise missing()
                files.space.finish(db, owner, journal)
        return {"artifact_id":key}


def clear(trash, owner, *, expired_only=True, expected=None):
    files = trash.files
    count = freed = failed = 0
    with trash.lock, files.space.lock(owner):
        with files.store.db.connection() as db:
            rows = list(db.execute("""SELECT artifact_id,size_bytes,sha256 FROM artifacts
                    WHERE user_id=? AND kind='screenshot' AND layout=2 AND status='available'
                    AND expires_at IS NOT NULL AND (?=0 OR expires_at<=?)
                    ORDER BY artifact_id""", (owner, int(expired_only), files.store.now())))
        if expected is not None and expected != [r[0] for r in rows]:
            raise HTTPException(409, "截图清单已变化，请刷新后重试。")
        for ident, size, digest in rows:
            try:
                path = artifact(files.storage, owner, ident, "screenshot")
                amount = 0
                if path.exists():
                    with path.open("rb") as fh:
                        if hashlib.file_digest(fh, "sha256").hexdigest() != digest:
                            raise ValueError("截图校验失败")
                    path.unlink()
                    amount = size
                with files.store.db.connection(write=True) as db:
                    db.execute("""DELETE FROM artifacts WHERE user_id=? AND artifact_id=?
                        AND kind='screenshot' AND status='available' AND expires_at IS NOT NULL""", (owner,ident))
                count += 1
                freed += amount
            except (OSError, HTTPException, ValueError):
                failed += 1
                log.warning("cache_cleanup_pending id=%s", ident)
    return {"removed":count, "released_bytes":freed, "failed":failed}


def sweep(trash):
    """只回收已登记的到期截图和本进程专用上传目录里的过期暂存文件。"""
    files = trash.files
    with files.store.db.connection() as db:
        owners = [r[0] for r in db.execute("SELECT user_id FROM users")]
    for owner in owners:
        try:
            clear(trash, owner)
            with files.space.lock(owner):
                folder = private(files.storage, owner, "temp", "uploads")
                cutoff = files.store.clock().timestamp() - 86400
                for path in files_under(folder):
                    if (path.parent == folder and re.fullmatch(r"pl-[a-z0-9_]{8}\.part", path.name)
                            and path.stat().st_mtime <= cutoff):
                        path.unlink()
        except (OSError, HTTPException):
            log.warning("cache_sweep_pending")
