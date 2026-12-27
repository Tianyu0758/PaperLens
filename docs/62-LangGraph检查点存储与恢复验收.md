# PaperLens 2.0｜LangGraph 检查点存储与恢复验收

**4B 更新**　[正式执行图](./73-LangGraph正式执行编排.md)和[图检查点持久化](./74-图检查点持久化.md)已接入独立 Worker。下文保留当时的设计与验证记录。

**2026-12-22 · 6F**　存储适配器已完成隔离验证。当前工作台仍使用原执行链路，正式库尚未建图检查点表。

## 1　存储分工

| 场景 | 检查点后端 | 数据位置 | 使用目的 |
| --- | --- | --- | --- |
| 正式运行 · 方案 B | `AsyncPostgresSaver` | 复用现有 PostgreSQL，独立使用 `paperlens_graph` | 不同 Worker 可以读取同一 Run 的进度 |
| 独立测试 · 方案 A | `AsyncSqliteSaver` | 每个用例独立的临时 SQLite 文件 | 本地验证执行图，免 Docker，结束即清理 |
| 部署前联调 | 与正式运行相同的适配器 | 一次性 PostgreSQL 17 容器 | 验证建表、并发、恢复和清理，不连接正式库 |

**任务归属和执行进度分开保存。** 业务 SQLite 继续保存会话与调用台账，后续增加 Task 目标、焦点以及阶段验收记录。检索库的 `paperlens_retrieval` 继续保存正文、向量和 BM25 索引。图检查点仅用于恢复当前 Run。Redis Streams 负责投递。

例如，问答 R1 已完成，汇报 R2 做完检索后暂停。用户说“继续”时，业务层找到汇报任务，核对证据后创建 R3 和新线程。若只是 R2 运行中的进程异常退出，接管者取得有效租约后才可从 R2 的有效检查点恢复。完整流程见[执行编排与恢复设计](./61-LangGraph执行编排与恢复设计.md)。

## 2　正式环境接入约定

1. 部署步骤调用 [prepare_graph_checkpoints](../app/db/graph_checkpoints.py)，传入现有检索引擎的 SQLAlchemy URL。通过独立 psycopg 异步连接限定 schema，不改检索连接池和业务 ORM。按 [PostgreSQL 检查点组件说明](https://pypi.org/project/langgraph-checkpoint-postgres/)启用自动提交、字典行和初始化迁移。
2. `paperlens_graph` 中由组件维护 `checkpoint_migrations`、`checkpoints`、`checkpoint_blobs`、`checkpoint_writes`。初始化与执行分开。Worker 使用 `graph_checkpoints(url)` 打开连接，检查 schema、表名与迁移版本。缺表、版本不匹配或连接失败会报错，禁止自动改写本机 SQLite。
3. 约定由后端生成 `thread_id = run_id`。权限、论文批次、调用台账及有效执行代次由业务层复核。检查点只保留必要进度和引用，避免保存凭证及论文全文。
4. Windows 上为使用 psycopg 异步连接的进程选择兼容的事件循环。本次只在 PostgreSQL 测试入口中设置。正式接入时隔离需要异步子进程的功能，参见 [Python 3.12 的平台差异](https://docs.python.org/3.12/library/asyncio-platforms.html)。

## 3　隔离验收

| 验收范围 | 结果 |
| --- | --- |
| [SQLite 独立测试](../tests/phase6_langgraph.py) | 8/8 通过 |
| [PostgreSQL 隔离联调](../tests/phase6_postgres.py) | 同样 8 项，加上 schema 隔离和并行 Run 清理共 10 项。修复后在新容器中连续 4 轮各 10/10 通过 |

两套后端都验证了简单任务有计划、不同话题隔离、汇报暂停后接续、失效证据不复用、最多 3 次重规划，以及模型调用前中断、结果未知、结果已保存三种恢复情形。每次执行重新建立图和连接。模型与业务台账使用测试替身。

**并发初始化的问题**　首次联调时，等待阻塞锁的进程与正在并发建索引的进程发生死锁。改用 `pg_try_advisory_lock`，未取得锁就结束本次事务，间隔 100 毫秒再试，最多等待 60 秒。每轮 PostgreSQL 测试都会先检查未初始化时拒绝运行，再让两个连接同时请求初始化。

**尚未验证**　不同 Run 并行测试通过。同一 Run 在租约失效后被新 Worker 接管、旧 Worker 迟到写回、真实模型调用、用户删除数据后的联动清理仍需另测。

## 4　复跑

在 PaperLens2.0 根目录使用 PowerShell。第一段只需 Python，第二段要求 Docker 已启动，临时容器使用随机端口和密码。

```powershell
$lab = Join-Path $env:TEMP ("paperlens-6f-" + [guid]::NewGuid().ToString("N"))
.\.venv\Scripts\python.exe -m venv $lab
$python = Join-Path $lab "Scripts\python.exe"
$env:LANGSMITH_TRACING = "false"
$env:LANGCHAIN_TRACING_V2 = "false"
& $python -m pip install "langgraph==1.3.5" "langgraph-checkpoint==4.4.1" "langgraph-checkpoint-sqlite==3.2.0" "pydantic==2.14.4"
& $python -B -X utf8 .\tests\phase6_langgraph.py
```

```powershell
& $python -m pip install -r .\requirements-graph.txt "SQLAlchemy==2.0.59" "alembic==1.20.1" "pgvector==0.5.1"
& $python -B -X utf8 -m tests.phase6_postgres
```
