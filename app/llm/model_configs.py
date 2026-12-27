"""按登录账号管理模型配置。所有写入都在短事务中完成，连接测试只在用户明确请求时执行。"""

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import uuid4

from app.accounts.auth import AuthError, stamp
from app.db.database import Database
from app.tasks.states import IN_FLIGHT
from app.llm.key_store import VERSION, KeyStore
from app.llm.model_checks import run_checks
from app.llm.model_schemas import DeleteConfig, Draft, EditConfig, NewConfig, PublicConfig, Version


def _public(row: sqlite3.Row) -> PublicConfig:
    report = row["last_test_result"]
    return PublicConfig(
        config_id=row["config_id"], config_name=row["config_name"], model_name=row["model_name"],
        base_url=row["base_url"], is_default=bool(row["is_default"]), key_configured=True,
        revision=row["revision"], created_at=row["created_at"], updated_at=row["updated_at"],
        last_test_at=row["last_test_at"], last_test_result=json.loads(report) if report else None,
    )


def _owned(db, owner: str, config_id: str, expected: Version | Draft | None = None):
    row = db.execute("SELECT * FROM user_model_configs WHERE user_id=? AND config_id=?",
                     (owner, config_id)).fetchone()
    if row is None:
        raise AuthError(404, "配置不存在")
    if expected and (expected.revision != row["revision"] or expected.updated_at != row["updated_at"]):
        raise AuthError(409, "配置已在其他页面更新，请刷新后重新确认。")
    return row


def _next_time(now: datetime, *rows) -> str:
    # 即使测试时钟没有前进，短时间连续编辑也必须有不同的并发校验值。
    return stamp(max([now] + [datetime.fromisoformat(row["updated_at"]) + timedelta(microseconds=1)
                             for row in rows]))


def _must_reenter() -> AuthError:
    return AuthError(422, "接口地址发生变化，请重新输入 API Key。")


def _unique_name(db, owner: str, name: str, exclude: str = "") -> None:
    if db.execute("SELECT 1 FROM user_model_configs WHERE user_id=? AND config_name=? AND config_id<>?",
                  (owner, name, exclude)).fetchone():
        raise AuthError(409, "该配置名称已被使用，请换一个名称。")


class ModelConfigs:
    def __init__(self, database: Database, keys: KeyStore, clock: Callable[[], datetime]):
        self.database = database
        self.keys = keys
        self.clock = clock

    def list_for(self, owner: str) -> list[PublicConfig]:
        with self.database.connection() as db:
            rows = db.execute("""SELECT * FROM user_model_configs WHERE user_id=?
                               ORDER BY is_default DESC,created_at,config_id""", (owner,))
            return [_public(row) for row in rows]

    def impact(self, owner: str, config_id: str):
        """在替换或删除配置前，统计本账号绑定的对话和在途任务。"""
        with self.database.connection() as db:
            db.execute("BEGIN")
            _owned(db, owner, config_id)
            sessions = db.execute("SELECT count(*) FROM sessions WHERE user_id=? AND model_config_id=?",
                                  (owner, config_id)).fetchone()[0]
            active = db.execute(f"""SELECT count(*) FROM runs r JOIN sessions s USING(session_id)
                                 WHERE s.user_id=? AND r.model_config_id=? AND r.status IN {IN_FLIGHT}""",
                                (owner, config_id)).fetchone()[0]
            return {"sessions": sessions, "active_runs": active}

    def create(self, owner: str, data: NewConfig) -> PublicConfig:
        with self.database.connection(write=True) as db:
            _unique_name(db, owner, data.config_name)
            first_for_user = not db.execute(
                "SELECT 1 FROM user_model_configs WHERE user_id=? LIMIT 1", (owner,)
            ).fetchone()
            empty = not db.execute("SELECT 1 FROM user_model_configs LIMIT 1").fetchone()
            config_id = str(uuid4())
            blob = self.keys.seal(data.api_key.get_secret_value(), owner, config_id, data.base_url, first=empty)
            now = stamp(self.clock())
            db.execute("""INSERT INTO user_model_configs
                       (config_id,user_id,config_name,model_name,base_url,api_key_ciphertext,
                        key_version,is_default,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                       (config_id, owner, data.config_name, data.model_name, data.base_url,
                        blob, VERSION, int(first_for_user), now, now))
            return _public(_owned(db, owner, config_id))

    def edit(self, owner: str, config_id: str, data: EditConfig) -> PublicConfig:
        with self.database.connection(write=True) as db:
            row = _owned(db, owner, config_id, data)
            name = data.config_name or row["config_name"]
            url = data.base_url or row["base_url"]
            model = data.model_name or row["model_name"]
            if url != row["base_url"] and data.api_key is None:
                raise _must_reenter()
            _unique_name(db, owner, name, config_id)
            changed = model != row["model_name"] or url != row["base_url"] or data.api_key is not None
            blob = row["api_key_ciphertext"]
            if data.api_key is not None:
                # 先验证现有密文，主密钥丢失或错误时绝不能用新密文覆盖原数据。
                self.keys.unseal(row)
                blob = self.keys.seal(data.api_key.get_secret_value(), owner, config_id, url, first=False)
            db.execute("""UPDATE user_model_configs SET config_name=?,base_url=?,model_name=?,
                       api_key_ciphertext=?,revision=?,updated_at=?,last_test_at=?,last_test_result=?
                       WHERE user_id=? AND config_id=?""",
                       (name, url, model, blob, row["revision"] + int(changed), _next_time(self.clock(), row),
                        None if changed else row["last_test_at"], None if changed else row["last_test_result"],
                        owner, config_id))
            return _public(_owned(db, owner, config_id))

    def set_default(self, owner: str, config_id: str, data: Version) -> PublicConfig:
        with self.database.connection(write=True) as db:
            row = _owned(db, owner, config_id, data)
            if not row["is_default"]:
                old = db.execute("SELECT updated_at FROM user_model_configs WHERE user_id=? AND is_default=1",
                                 (owner,)).fetchone()
                now = _next_time(self.clock(), row, old)
                db.execute("UPDATE user_model_configs SET is_default=0,updated_at=? WHERE user_id=? AND is_default=1",
                           (now, owner))
                db.execute("UPDATE user_model_configs SET is_default=1,updated_at=? WHERE user_id=? AND config_id=?",
                           (now, owner, config_id))
            return _public(_owned(db, owner, config_id))

    def delete(self, owner: str, config_id: str, data: DeleteConfig) -> None:
        with self.database.connection(write=True) as db:
            row = _owned(db, owner, config_id, data)
            replacement = data.replacement_config_id
            if replacement and (not row["is_default"] or replacement == config_id):
                raise AuthError(422, "请核对要删除的配置和接替项。")
            other = _owned(db, owner, replacement) if replacement else None
            if row["is_default"] and other is None and db.execute(
                "SELECT 1 FROM user_model_configs WHERE user_id=? AND config_id<>? LIMIT 1", (owner, config_id)
            ).fetchone():
                raise AuthError(409, "请先指定新的默认配置。")
            db.execute("DELETE FROM user_model_configs WHERE user_id=? AND config_id=?", (owner, config_id))
            if other:
                db.execute("UPDATE user_model_configs SET is_default=1,updated_at=? WHERE user_id=? AND config_id=?",
                           (_next_time(self.clock(), other), owner, replacement))

    def check_saved(self, owner: str, config_id: str, data: Version, verify_login: Callable) -> PublicConfig:
        with self.database.connection() as db:
            original = _owned(db, owner, config_id, data)

        def get_key():
            verify_login()
            with self.database.connection() as db:
                return self.keys.unseal(_owned(db, owner, config_id, data))

        result = run_checks(original["base_url"], original["model_name"], get_key)
        verify_login()
        with self.database.connection(write=True) as db:
            _owned(db, owner, config_id, data)
            db.execute("""UPDATE user_model_configs SET last_test_at=?,last_test_result=?
                       WHERE user_id=? AND config_id=? AND revision=?""",
                       (stamp(self.clock()), json.dumps(result), owner, config_id, data.revision))
            return _public(_owned(db, owner, config_id))

    def check_draft(self, owner: str, data: Draft, verify_login: Callable) -> dict:
        def get_key():
            verify_login()
            if data.source_config_id:
                with self.database.connection() as db:
                    row = _owned(db, owner, data.source_config_id, data)
                    if data.api_key is None:
                        if row["base_url"] != data.base_url:
                            raise _must_reenter()
                        return self.keys.unseal(row)
            return data.api_key.get_secret_value()

        return run_checks(data.base_url, data.model_name, get_key)
