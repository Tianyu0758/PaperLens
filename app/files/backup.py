"""停服后备份、离线校验、恢复到空副本。PostgreSQL 只传输固定表的数据，不执行备份中的 SQL。"""

import argparse
import hashlib
import json
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import text

from app.db.migrations import FILES, ROOT, TARGETS, inspect_file
from app.db.models.retrieval import RetrievalBase
from app.db.postgres import REVISION, inspect_retrieval, prepare_retrieval, retrieval_engine
from app.files.offline import exclusive
from app.files.paths import artifact, checked, files_under, private, identifier
from app.llm.key_store import KeyStore, VERSION, default_key_path

TABLES = RetrievalBase.metadata.sorted_tables
FORMAT = {"format":1, "sqlite":TARGETS, "retrieval":REVISION, "model_key_version":VERSION}

# 支持先在旧库上停服备份再迁移。还原只恢复原结构，升级由离线命令显式执行。
PREVIOUS = {**FORMAT, "sqlite": {"agent":"agent_0004", "catalog":"catalog_0002"}}

QUEUE_FORMAT = {**FORMAT, "sqlite": {"agent":"agent_0005", "catalog":"catalog_0003"}}
MEMORY_FORMAT = {**FORMAT, "sqlite": {"agent":"agent_0006", "catalog":"catalog_0003"}}
DELIVERY_FORMAT = {**FORMAT, "sqlite": {"agent":"agent_0007", "catalog":"catalog_0003"}}
FOCUS_FORMAT = {**FORMAT, "sqlite": {"agent":"agent_0008", "catalog":"catalog_0003"}}
ROUTE_FORMAT = {**FORMAT, "sqlite": {"agent":"agent_0009", "catalog":"catalog_0003"}}
SUPPORTED = (FORMAT, ROUTE_FORMAT, FOCUS_FORMAT, DELIVERY_FORMAT, MEMORY_FORMAT, QUEUE_FORMAT, PREVIOUS)


def local_format(data):
    versions = {name: inspect_file(data / filename, name, check_data=True)
                for name, filename in FILES.items()}
    for schema in SUPPORTED:
        if versions == schema["sqlite"]:
            return schema
    raise ValueError("两库不属于同一受支持版本，请核对迁移状态。")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory(root):
    return {p.relative_to(root).as_posix(): [p.stat().st_size,digest(p)]
            for p in files_under(root) if p != root / "manifest.json"}


def verify(root):
    root = root.resolve()
    meta = json.loads(checked(root / "manifest.json").read_text(encoding="utf-8"))
    if meta["schema"] not in SUPPORTED or inventory(root) != meta["files"]:
        raise ValueError("清单不完整、版本不兼容或文件校验失败。")
    for name in [*("data/"+v for v in FILES.values()), *("retrieval/"+t.name+".copy" for t in TABLES)]:
        if name not in meta["files"]:
            raise ValueError("缺少数据库快照。")
    return meta


def empty_target(root, dest):
    root, dest = root.resolve(), dest.resolve()
    if dest.exists() or dest.is_relative_to(root) or root.is_relative_to(dest):
        raise ValueError("目标须为源目录之外尚不存在的新目录。")
    # 目标必须全新，避免运行中目录被覆盖。
    dest.mkdir(parents=True, mode=0o700)
    (dest/"data").mkdir()
    (dest/"storage").mkdir()
    return dest


def connection(path):
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return closing(db)


def check_local(root, key, schema=FORMAT):
    """还原前检查元数据引用及主密钥可用性，不输出模型凭证。"""
    if local_format(root/"data") != schema:
        raise ValueError("本地数据库版本与清单不匹配。")
    for filename in FILES.values():
        path = root/"data"/filename
        with connection(path) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("本地库校验失败。")
    storage = root/"storage"
    with connection(root/"data"/FILES["agent"]) as db:
        for record in db.execute("SELECT * FROM user_model_configs"):
            KeyStore(key).unseal(record)
        for row in db.execute("SELECT * FROM artifacts"):
            path = artifact(storage, row["user_id"], row["artifact_id"], row["kind"], row["layout"])
            if path.stat().st_size != row["size_bytes"] or digest(path) != row["sha256"]:
                raise ValueError("成果文件校验失败。")
    with connection(root/"data"/FILES["catalog"]) as db:
        for owner,pid,sha,active in db.execute("SELECT user_id,paper_id,file_sha256,active_ingestion_id FROM papers"):
            folder = private(storage,owner,"papers",identifier(pid))
            source = checked(folder/"source.pdf")
            if (source.exists() or active) and digest(source) != sha:
                raise ValueError("PDF 原件校验失败。")
            if active:
                batch = folder/identifier(active)
                if not batch.is_dir():
                    batch = folder/"ingestions"/active
                for name in ("sections.json","manifest.json"):
                    json.loads((batch/name).read_bytes())


def check_batches(root, conn):
    """避免连错检索库。按账号、论文、批次核对每条已有目录记录。"""
    with connection(root/"data"/FILES["catalog"]) as db:
        scopes = {tuple(r) for r in db.execute("""SELECT user_id,paper_id,ingestion_id
                   FROM papers JOIN ingestions USING(paper_id)""")}
        expected = {tuple(r[:4]):r[4] for r in db.execute("""SELECT user_id,paper_id,ingestion_id,chunk_id,text_sha256
                    FROM papers JOIN chunks USING(paper_id)""")}
    rows = conn.execution_options(stream_results=True).execute(text("""SELECT user_id::text,paper_id::text,
            ingestion_id::text,chunk_id::text,text FROM paperlens_retrieval.chunk_contents"""))
    for row in rows:
        if tuple(row[:3]) not in scopes:
            raise ValueError("检索库含当前工作目录以外的论文批次。")
        sha = expected.pop(tuple(row[:4]), None)
        if sha and sha != hashlib.sha256(row[4].encode()).hexdigest():
            raise ValueError("切片正文与目录不一致。")
    if expected:
        raise ValueError("检索库缺少对应的论文切片。")


def transfer(conn, root, *, restore=False):
    raw = conn.connection.driver_connection
    for table in TABLES:
        columns = ",".join(column.name for column in table.columns)
        path = root/"retrieval"/(table.name+".copy")
        direction = "FROM STDIN" if restore else "TO STDOUT"
        with path.open("rb" if restore else "xb") as stream, raw.cursor() as cur:
            with cur.copy(f"COPY {table.fullname} ({columns}) {direction}") as copy:
                if restore:
                    while chunk := stream.read(1024*1024):
                        copy.write(chunk)
                else:
                    for block in copy:
                        stream.write(block)


def create(root, destination, engine, key):
    root = root.resolve()
    data = root/"data"
    with exclusive(data/FILES["agent"]):
        schema = local_format(data)
        if (data/"restore.pending").exists():
            raise ValueError("恢复未完成，拒绝创建快照。")
        dest = empty_target(root,destination)
        (dest/"retrieval").mkdir()
        for filename in FILES.values():
            snapshot = dest/"data"/filename
            with connection(data/filename) as source, closing(sqlite3.connect(snapshot)) as target:
                source.backup(target)
                target.execute("PRAGMA journal_mode=DELETE")
        # 主密钥不在存储树中，额外拒绝误放的密钥文件。
        for source in files_under(root/"storage"):
            if source.suffix.lower() == ".key" or source.resolve() == key.resolve():
                raise ValueError("存储目录含密钥，请分开备份。")
            path = dest/source.relative_to(root)
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source,path)
        check_local(dest, key, schema)
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn, conn.begin():
            conn.exec_driver_sql("SET TRANSACTION READ ONLY")
            if inspect_retrieval(conn) != REVISION:
                raise ValueError("检索库尚未初始化。")
            check_batches(dest,conn)
            transfer(conn,dest)
        meta = {"schema":schema, "id":str(uuid4()), "time":datetime.now(UTC).isoformat(),
                "source_port":engine.url.port, "files":inventory(dest)}
        late = dest/"manifest.part"
        late.write_text(json.dumps(meta,indent=2,ensure_ascii=False),encoding="utf-8")
        late.replace(dest/"manifest.json")
        return verify(dest)


def restore(root, destination, engine, key):
    root = root.resolve()
    meta = verify(root)
    if engine.url.port == meta["source_port"]:
        raise ValueError("恢复必须使用另一个端口上的独立检索库。")
    with engine.connect() as conn:
        if inspect_retrieval(conn) != "empty":
            raise ValueError("恢复目标需要空白的 PostgreSQL 检索库。")
    dest = empty_target(root,destination)
    with exclusive(dest/"data"/FILES["agent"]):
        return _restore_locked(root, dest, engine, key, meta)


def _restore_locked(root, dest, engine, key, meta):
    marker = dest/"data"/"restore.pending"
    marker.touch()
    for folder in ("data","storage"):
        for source in files_under(root/folder):
            rel = source.relative_to(root)
            path = dest/rel
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source,path)
            if digest(path) != meta["files"][rel.as_posix()][1]:
                raise ValueError("副本校验失败。")
    check_local(dest, key, meta["schema"])
    with closing(sqlite3.connect(dest/"data"/FILES["agent"])) as db:
        db.execute("DELETE FROM auth_sessions")
        db.commit()
    prepare_retrieval(engine)
    with engine.begin() as conn:
        for table in TABLES:
            conn.exec_driver_sql(f"LOCK TABLE {table.fullname} IN ACCESS EXCLUSIVE MODE")
            if conn.exec_driver_sql(f"SELECT 1 FROM {table.fullname} LIMIT 1").first():
                raise ValueError("检索库已被使用，放弃恢复。")
        transfer(conn,root,restore=True)
        check_batches(dest,conn)
    marker.unlink()
    return meta


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("create","verify","restore"))
    parser.add_argument("--source",type=Path)
    parser.add_argument("--to",type=Path)
    args = parser.parse_args()
    if args.action != "create" and not args.source:
        parser.error("请指定备份目录 --source")
    if args.action != "verify" and not args.to:
        parser.error("请指定全新目录 --to")
    if args.action == "verify":
        result = verify(args.source)
    else:
        engine = retrieval_engine()
        try:
            method = create if args.action == "create" else restore
            result = method(args.source or ROOT,args.to,engine,default_key_path())
        finally:
            engine.dispose()
    print("操作完成", result["id"], "校验文件数", len(result["files"]))


if __name__ == "__main__":
    main()
