"""统一启动 PaperLens，检查本机服务，按相反顺序关闭本次管理的进程及容器。"""

import argparse
import asyncio
import getpass
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack, closing

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.db import migrate, postgres
from app.db.migrations import FILES, TARGETS, SchemaError, inspect_file
from app.files.offline import Busy, exclusive, file_lock
from app.rag.settings import RagSettings
from app.tasks.streams import connect, connection_settings
from scripts.runtime import (ROOT, STATE, check_children, check_port, docker, ensure_docker,
                             http_ok, launch, locked, model_files, models_command, port, start_container, wait_ready)

LOCK, STOP, INFO = (STATE / name for name in ("manager.lock", "stop", "status.json"))
DATA = ROOT / "data"
ORIGIN = "http://127.0.0.1:18191"


def password(key, label):
    if not os.getenv(key):
        if not sys.stdin.isatty():
            raise RuntimeError(f"请在交互式终端输入{label}，或设置 {key}。")
        value = getpass.getpass(f"{label}（已有服务请使用原密码，输入不回显）> ")
        if not value:
            raise ValueError(f"{label}不能为空。")
        os.environ[key] = value


def check_sqlite(initialize):
    states = {name: inspect_file(DATA / filename, name) for name, filename in FILES.items()}
    if states == TARGETS:
        return
    if initialize and all(s == "missing" for s in states.values()):
        if migrate.main(["upgrade"]) == 0:
            return
    raise RuntimeError(f"SQLite 状态 {states}。首次全新安装请加 --init，已有库先按 README 备份并迁移。")


def check_postgres(initialize):
    engine = postgres.retrieval_engine()
    try:
        with engine.connect() as conn:
            version = postgres.inspect_retrieval(conn)
        if version == "empty" and initialize:
            # 防止已有论文的用户意外接上全新空检索库。
            path = DATA / FILES["catalog"]
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM papers LIMIT 1").fetchone():
                    raise RuntimeError("论文目录非空但检索库为空，请核对端口、数据卷和备份。")
            with exclusive(DATA / FILES["agent"]):
                version = postgres.prepare_retrieval(engine)
        if version != postgres.REVISION:
            raise RuntimeError("检索库为空。首次全新安装请加 --init，已有论文请先核对数据卷。")
        print("PostgreSQL + pgvector  " + version)
        from app.db.graph_checkpoints import prepare_graph_checkpoints, run_async
        from psycopg import Error as PostgresError
        try:
            run_async(prepare_graph_checkpoints(engine.url))
        except PostgresError:
            raise RuntimeError("图检查点初始化失败，请检查 PostgreSQL 权限及连接。") from None
        print("LangGraph  paperlens_graph 已就绪")
    except SQLAlchemyError:
        raise RuntimeError("检索库连接或校验失败，请确认原数据库密码、端口和迁移版本。") from None
    finally:
        engine.dispose()


async def check_redis():
    try:
        async with connect() as client:
            await client.ping()
    except RedisError:
        raise RuntimeError("Redis 连接失败，请核对队列密码和端口。") from None


def prepare_options(args):
    """正常启动固定使用完整链路。仅显式打开维护入口时跳过论文服务。"""
    if args.web_only:
        if args.legacy_services:
            raise ValueError("--web-only 不能与论文服务或队列同时启用。")
        os.environ.update(PAPERLENS_QA_QUEUE="local", PAPERLENS_RAG_QUEUE="local")
        for var in ("PG_PASSWORD", "GROBID_URL", "EMBEDDING_URL", "RERANKER_URL", "TOKENIZER"):
            os.environ.pop("PAPERLENS_" + var, None)
        return RagSettings.from_env(), None
    folder, wsl_python = model_files()
    number = port("PAPERLENS_MODEL_PORT", 18083)
    check_port(number)
    address = f"http://127.0.0.1:{number}"
    os.environ.update(
        PAPERLENS_QA_QUEUE="redis", PAPERLENS_RAG_QUEUE="redis",
        PAPERLENS_GROBID_URL="http://127.0.0.1:" + str(port("PAPERLENS_GROBID_PORT", 8070)),
        PAPERLENS_EMBEDDING_URL=address, PAPERLENS_RERANKER_URL=address,
        PAPERLENS_EMBEDDING_MODEL="Qwen/Qwen3-Embedding-0.6B",
        PAPERLENS_TOKENIZER=os.getenv("PAPERLENS_TOKENIZER") or str(folder / "Qwen3-Embedding-0.6B/tokenizer.json"),
    )
    return RagSettings.from_env(), models_command(number, folder, wsl_python)


def start(args):
    processes, containers = {}, {}
    endpoints = {"api": ORIGIN + "/health"}
    with file_lock(LOCK), ExitStack() as stack:
        STOP.unlink(missing_ok=True)
        INFO.unlink(missing_ok=True)
        stack.callback(STOP.unlink, missing_ok=True)
        stack.callback(INFO.unlink, missing_ok=True)
        check_port(18191)
        with exclusive(DATA / FILES["agent"]):
            pass  # 已经手动启动的工作台或 Worker 不纳入本次管理。
        config, model_cmd = prepare_options(args)
        if not args.web_only:
            print("完整增强模式  Grobid · Qwen3 分词与向量 · BM25 · 重排 · Redis 双 Worker")
            password("PAPERLENS_PG_PASSWORD", "PostgreSQL 密码")
            password("PAPERLENS_REDIS_PASSWORD", "Redis 密码，首次请自设 8–128 位英文、数字、下划线或短横线")
            connection_settings()
            ensure_docker()
        check_sqlite(args.init)
        if not args.web_only:
            containers["retrieval"] = start_container(stack, "retrieval", port("PAPERLENS_PG_PORT", 25432))
            check_postgres(args.init)
            number = port("PAPERLENS_REDIS_PORT", 26379)
            containers["queue"] = start_container(stack, "queue", number)
            asyncio.run(check_redis())
            containers["grobid"] = start_container(stack, "grobid", port("PAPERLENS_GROBID_PORT", 8070))
            endpoints["grobid"] = config.grobid_url + "/api/isalive"
            wait_ready("Grobid", lambda: http_ok(endpoints["grobid"]), processes, 135)
            processes["models"] = launch(stack, "models", model_cmd)
            for name, address in (("embedding", config.embedding_url), ("reranker", config.reranker_url)):
                endpoints[name] = address + "/health"
                wait_ready(name, lambda: http_ok(endpoints[name]), processes, 150)
        processes["api"] = launch(stack, "api")
        wait_ready("api", lambda: http_ok(endpoints["api"]), processes)
        if not args.web_only:
            for role in ("agent", "rag"):
                processes[role] = launch(stack, role)
                wait_ready(role, lambda: locked(DATA / ".locks" / (role + ".lock")), processes)
        check_children(processes)
        summary = dict(containers=containers, endpoints=endpoints, roles=list(processes),
                       mode="web-only" if args.web_only else "enhanced")
        temp = INFO.with_suffix(".tmp")
        temp.write_text(json.dumps(summary), encoding="utf-8")
        temp.replace(INFO)
        print(f"PaperLens 已启动  {summary['mode']}  {ORIGIN}/")
        print("保留此窗口。按 Ctrl+C 或在另一个终端运行 PaperLens.cmd stop 停止。")
        while not STOP.exists():
            check_children(processes)
            time.sleep(.5)


def status():
    if not locked(LOCK):
        print("启动器未运行。" + ("检测到独立运行的工作台。" if http_ok(ORIGIN + "/health") else ""))
        return 0
    if not INFO.is_file() or STOP.exists():
        print("正在停止 …" if STOP.exists() else "正在启动 …")
        return 0
    state = json.loads(INFO.read_text(encoding="utf-8"))
    print(f"PaperLens  {state['mode']}  {ORIGIN}/")
    checks = {}
    for name, ident in state["containers"].items():
        try:
            checks[name] = docker("inspect", "--format", "{{if .State.Health}}{{.State.Health.Status}}"
                                  "{{else}}{{.State.Status}}{{end}}", ident) in ("healthy", "running")
        except RuntimeError:
            checks[name] = False
    for name, url in state["endpoints"].items():
        checks[name] = http_ok(url)
    for role in ("agent", "rag"):
        if role in state["roles"]:
            checks[role + " worker"] = locked(DATA / ".locks" / (role + ".lock"))
    for name, ok in checks.items():
        print(f"  {name:15} {'OK' if ok else '未就绪'}")
    return 0 if all(checks.values()) else 1


def stop():
    if not locked(LOCK):
        print("没有由本目录启动器管理的服务。")
        return
    STOP.touch()
    print("已请求停止，等待工作台和依赖退出 …")
    with file_lock(LOCK, timeout=120):
        print("已停止。数据卷和原本运行的容器已保留。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("start", help="启动完整增强模式", description="默认启动 Grobid、混合检索、重排及 Redis 双 Worker。")
    run.add_argument("--init", action="store_true", help="仅首次初始化缺失的 SQLite 和空检索库")
    # 兼容旧的启动命令，任意组合都使用完整增强模式。
    run.add_argument("--queue", "--grobid", "--models", dest="legacy_services", action="store_true", help=argparse.SUPPRESS)
    run.add_argument("--web-only", action="store_true", help="维护入口，仅打开工作台，不提供论文服务")
    sub.add_parser("status", help="查看本目录工作台状态")
    sub.add_parser("stop", help="关闭本目录启动器管理的服务")
    args = parser.parse_args()
    try:
        if args.action == "status":
            return status()
        if args.action == "stop":
            stop()
        else:
            start(args)
    except KeyboardInterrupt:
        print("已收到中断信号。")
    except (Busy, SchemaError, RuntimeError, ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"PaperLens 启动器：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
