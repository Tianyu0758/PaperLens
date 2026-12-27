"""在两个独立临时 PostgreSQL 容器间执行完整备份及恢复，不连接个人账号或开发库。"""

import os
import shutil
import sqlite3
from contextlib import closing

import pytest

from app.db.postgres import prepare_retrieval
from app.files.backup import create, restore, verify
from app.llm import provider
from app.presentation import presentation_service
from tests.agent_fixtures import DemoModel
from tests.pg_fixture import temporary_postgres
from tests.test_agent import simulated_inspection, find, file_list
from tests.test_chat import setup, done, send
from tests.test_papers import running


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.skipif(os.getenv("PAPERLENS_TEST_POSTGRES")!="1",reason="需要两个临时检索库")
async def test_restore_clone(tmp_path,monkeypatch):
    monkeypatch.setattr(provider,"post_message",DemoModel())
    monkeypatch.setattr(presentation_service,"_inspect",simulated_inspection)
    root=tmp_path/"workspace"
    data=root/"data"
    key=data/"secrets"/"model-v1.key"
    snapshot=tmp_path/"snapshot"
    dest=tmp_path/"clone"
    with temporary_postgres() as original:
        prepare_retrieval(original)
        async with running(data) as (app,c):
            uid,pid,chat,request=await setup(c)
            await done(c,await send(c,chat,dict(request,mode="agent",question="生成组会 HTML")))
            html=find(await file_list(c,chat),"html")
            with pytest.raises(RuntimeError,match="正在使用"):
                create(root,snapshot,original,key)
        # 测试工厂把 storage 放在数据库旁，生产环境放在项目根目录。
        shutil.copytree(data/"storage",root/"storage")
        meta=create(root,snapshot,original,key)
        assert verify(snapshot)==meta
        assert not list(snapshot.rglob("*.key"))
        with pytest.raises(ValueError,match="端口"):
            restore(snapshot,dest,original,key)
        with temporary_postgres() as target:
            with pytest.raises(Exception,match="密钥"):
                restore(snapshot,tmp_path/"bad-key",target,tmp_path/"missing.key")
            restore(snapshot,dest,target,key)
            with target.connect() as conn:
                assert conn.exec_driver_sql("SELECT count(*) FROM paperlens_retrieval.bm25_postings").scalar()>0
            with closing(sqlite3.connect(dest/"data"/"agent.sqlite3")) as db:
                assert db.execute("SELECT count(*) FROM auth_sessions").fetchone()[0]==0
                assert db.execute("SELECT count(*) FROM artifacts WHERE user_id=?",(uid,)).fetchone()[0]>0
            assert (dest/"storage"/"users"/uid/"artifacts"/"presentations"/(html["artifact_id"]+".html")).is_file()
            with pytest.raises(ValueError,match="空白"):
                restore(snapshot,tmp_path/"nonempty",target,key)
        next(snapshot.rglob("*.html")).write_bytes(b"modified")
        with pytest.raises(ValueError,match="校验"):
            verify(snapshot)
