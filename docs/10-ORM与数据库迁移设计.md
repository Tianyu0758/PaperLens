# PaperLens 2.0 · 同步 ORM 与数据库迁移设计

**2C-1 至 2C-3 已接入单篇工作台。** 三个库均已建立独立的 Alembic 迁移历史。 [2B](./09-切片存储与向量检索设计.md) 已确定 SQLite 保留 14 张业务表，PostgreSQL 增加 2 张。Pydantic 继续负责接口校验，Alembic 负责结构升级。保留 FastAPI 的异步任务调度和 SSE 事件流。当前 SQLite 版本为 `agent_0002` 和 `catalog_0002`，检索库为 `retrieval_0001`。跨论文对话和独立 Worker 属于后续计划。

选型依据是当前的个人及小团队使用场景，以及已有的线程池调用方式。把数据库访问集中在短同步函数里，可以沿用现有对话、入库和事件轮询的调用方式，减少跨层改动。后续接入 Redis 或独立 Worker 时仍可使用这套仓库方法。

## 1. 用一次追问理解 ORM

用户打开原来的对话，问“这篇论文用什么方法”。接口层用 Pydantic 校验请求，服务层判断账号、对话和论文是否可用，数据库访问层通过 SQLAlchemy 读取对应记录。

| 概念 | 在 PaperLens 中的例子 |
| --- | --- |
| ORM 模型 | Python 类 `Paper` 对应 `papers` 表。某个实例表示一篇论文的记录，`paper.active_ingestion_id` 表示当前可检索的入库批次 |
| `Engine` | 管理一个数据库的连接。API 和未来的 Worker 在各自进程内初始化所需引擎 |
| `sessionmaker` | 绑定到对应引擎的会话工厂，进程内复用 |
| `Session` | 一段短数据库操作使用的会话，由执行操作的线程创建和关闭。与登录状态 `auth_sessions`、历史对话 `sessions` 分开 |
| Repository | 封装“按登录用户读取当前可用论文”等查询。调用者必须提供从登录态取得的账号，不能仅凭论文 ID 读正文 |
| Alembic | 记录每个库已应用的结构变更，按顺序执行后续迁移，例如为切片增加正文摘要列 |

### 三个数据库如何接入

| 数据库 | SQLAlchemy 同步驱动 | 并发与事务边界 |
| --- | --- | --- |
| Agent SQLite | `sqlite+pysqlite` | 任务、用户消息和排队事件共用一次短写事务。发送 SSE 前释放连接 |
| RAG SQLite | `sqlite+pysqlite` | 登记批次、启用批次分别提交。解析与模型等待期间不占用写锁 |
| PostgreSQL + pgvector | `postgresql+psycopg` | 用 Psycopg 3 批量保存切片、向量、词频。每次查询限定账号和有效批次 |

SQLite 使用 [Python 自带的 sqlite3 驱动](https://docs.sqlalchemy.org/en/20/dialects/sqlite.html#pysqlite)，每个文件保持短写事务和有限锁等待。PostgreSQL 用 [`create_engine` 选择 Psycopg 3 同步接口](https://docs.sqlalchemy.org/en/20/dialects/postgresql.html#psycopg)。单条查询的执行效率通过索引、执行计划和实际耗时检查。

下面以查询一篇论文的有效批次为例。账号来自服务端登录态。异步调用方通过 `await asyncio.to_thread(active_batch, catalog_sessions, owner, paper_id)` 一次提交整个读操作。传入的是会话工厂，返回值是批次 ID 或空值。

```python
# 仅查询本人的有效批次。
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.db.models.catalog import Ingestion, Paper


def active_batch(factory: sessionmaker[Session], owner: str, paper_id: str) -> str | None:
    with factory() as db:
        query = select(Paper.active_ingestion_id).join(
            Ingestion,
            (Ingestion.paper_id == Paper.paper_id)
            & (Ingestion.ingestion_id == Paper.active_ingestion_id),
        ).where(
            Paper.user_id == owner,
            Paper.paper_id == paper_id,
            Paper.status == "ready",
            Ingestion.status == "ready",
        )
        return db.scalar(query)
```

示意仅演示会话边界。实际接口保留[论文存储](../app/rag/store.py)对无权限、未就绪以及指定批次已失效的不同处理。

### 目标流程中一次请求如何经过三个库

1. **Agent SQLite** 读取本人对话和范围偏好，检查模型配置与重复请求。已经完成的相同请求直接返回原任务。
2. **RAG SQLite** 校验论文所有者和状态，确定允许查询的论文与有效批次配对。单篇精读只有一对，范围内比较可能有多对。
3. **Agent SQLite** 在短事务中复核对话状态，写任务、用户消息和排队事件。相同请求不能创建两个任务。范围选择变化也要纳入请求一致性校验。
4. **PostgreSQL** 在确定的范围内找 BM25 和向量候选，再批量取得需要的正文。排序、候选上限和查询范围见 [2B 检索规则](./09-切片存储与向量检索设计.md)。
5. **RAG SQLite 和 Agent SQLite** 在把证据发给模型前、保存结果前复核来源。权限或批次变化时中止受影响的步骤。回答、引用、终态和完成事件在同一 Agent 库事务中保存。

不跨模型调用、文件读写、重排服务或 SSE 等待持有数据库事务。事件流每次读取一批事件后释放连接。数据库返回普通数据对象，避免离开事务后再隐式加载 ORM 关联。

### 存储代码的职责

保持对外 HTTP 接口的行为和权限边界，优先在现有存储类内部替换数据库访问代码。异步服务负责调度同步函数，仓库层只处理同步会话和 SQL。

| 代码位置 | 职责 |
| --- | --- |
| [app/db/engines.py](../app/db/engines.py) | 通过 `create_engine` 建立同步引擎。每个连接启用外键，写事务使用 `BEGIN IMMEDIATE`，锁等待上限 5 秒 |
| [app/db/database.py](../app/db/database.py) | 各库独立的 `sessionmaker`。通过 `session()` 获取读会话，`session(write=True)` 开启写事务。保留 `connection()` 供尚未迁移的原生 SQL 使用 |
| [app/db/migrations.py](../app/db/migrations.py) | 只读预检两库、核对结构、按库升级并验证版本与外键 |
| [app/db/models/agent.py](../app/db/models/agent.py) | 11 张 Agent 表，含账号、对话、任务、文件和回收站 |
| [app/db/models/catalog.py](../app/db/models/catalog.py) | 3 张 RAG 目录表。当前切片仍含正文 |
| [app/db/models/retrieval.py](../app/db/models/retrieval.py) | PostgreSQL 正文、向量与 BM25 倒排记录 |
| [app/rag/retrieval_store.py](../app/rag/retrieval_store.py) | 按批次写入、检索、校验和清理。批量写入及排名可用 SQLAlchemy Core 和参数化 SQL，通过同步 `Session` 或 `Connection` 执行 |

### 同步事务如何配合异步接口

1. **调度。** 普通 `def` 路由可以直接调用同步存储方法。`async def` 路由和 SSE 使用 `asyncio.to_thread` 或 `run_in_threadpool` 调度整个同步操作，避免数据库等待阻塞事件循环。已经在工作线程中执行的函数直接调用仓库。[FastAPI 线程池说明](https://fastapi.tiangolo.com/async/#very-technical-details)
2. **事务。** 在同一个同步函数内创建、使用并关闭 `Session`。读操作使用 `with factory() as db`，写操作使用 `with factory.begin() as db`，正常退出提交，异常退出回滚。同库原子操作共享本次会话。禁止把一次事务的多条 SQL 拆给不同线程，或在请求之间复用会话。[SQLAlchemy 会话并发规则](https://docs.sqlalchemy.org/en/20/orm/session_basics.html#is-the-session-thread-safe-is-asyncsession-safe-to-share-in-concurrent-tasks)
3. **连接。** FastAPI 的 [lifespan](../app/main.py) 和未来的独立 Worker 各自初始化需要的引擎。进程间传任务 ID，禁止传数据库连接或会话。按进程总数控制连接池与并发上限。关闭时先停收任务，等在途操作结束，再逐库 `engine.dispose()`。[SQLAlchemy 多进程连接池说明](https://docs.sqlalchemy.org/en/20/core/pooling.html#using-connection-pools-with-multiprocessing-or-os-fork)
4. **超时与取消。** [取消等待不能保证停止已经运行的线程](https://docs.python.org/3/library/concurrent.futures.html#concurrent.futures.Future.cancel)。浏览器断开 SSE 只结束订阅。写入应设置有限的锁等待和查询超时，并在提交关键状态前检查任务状态。若客户端未收到结果，先按请求 ID 或批次 ID 核对是否已提交，避免重复写入或误删已生效批次。

PostgreSQL 按需连接，设置有限的连接等待时间。连接或版本不可用时仅暂停论文相关操作。登录、历史和已有文件下载不等待 PostgreSQL。启动时的回收站恢复将依赖 PostgreSQL 的清理留在待重试状态。

### 现有代码的迁移边界

| 现有路径 | 迁移要求 |
| --- | --- |
| [对话任务](../app/chat/chat_service.py)、[模型切换](../app/chat/model_switches.py)、[论文网关](../app/rag/paper_routes.py) | 保留线程池调度。存储方法返回普通数据。模型调用和外部请求开始前，数据库会话已关闭 |
| [SSE 事件流](../app/chat/chat_routes.py) | 每次按游标读取一批事件，释放数据库连接后再向浏览器发送或等待下一批。禁止在整个连接期间占用工作线程或数据库会话 |
| [内部 RAG 接口](../app/rag/internal.py) 与 [入库线程池](../app/rag/service.py) | 保留有界入库线程池。只向后台传递账号、论文、批次等值。登记、写入、启用分别开短事务，PDF 解析、分词和模型调用在事务外完成 |
| [回收站](../app/files/trash.py) 与 [清理任务](../app/files/trash_cleanup.py) | 保留同步临界区。进程间通过条件更新、唯一约束和幂等校验协调。使用独立的非池化连接执行 SQLite 的 `ATTACH`，随操作结束关闭物理连接，避免附加库残留 |
| [应用启动](../app/main.py) 与 [批次恢复](../app/rag/store.py) | 单进程阶段保留原恢复语义。引入独立 Worker 前改为只接管确认过期的任务，禁止任一进程上线时把其他进程仍在处理的任务全部标成中断 |

## 2. 用一次加字段理解 Alembic

在 [PaperStore.finish](../app/rag/store.py) 中，原来的 `INSERT INTO chunks VALUES ...` 按顺序传入 9 个值。给表增加第 10 列 `text_sha256` 后，即使新列允许为空，原语句也会失败。

内存演练复用了当前建表定义和原插入语句。增加可空列后出现 `table chunks has 10 columns but 9 values were supplied`。2C-1 已用 SQLAlchemy Core 显式绑定列名并通过同步会话批量写入。测试在临时库里增加可空列后重新入库，实际写入成功。初始基线仍保持原来的 9 列。2C-3 通过后续修订初始化新目录，本次不回填已有论文。

### 先核实旧库结构

用当前源码在两个空的内存 SQLite 库中建表得到下表。显式索引数不含 SQLite 自动创建的内部索引，括号内为其中的部分索引数量。

| 库 | 业务表 | 显式索引 | 触发器 | 视图 | 生成列 |
| --- | ---: | ---: | ---: | ---: | ---: |
| [Agent SQLite](../migrations/agent/baseline.sql) | 11 | 18（8） | 3 | 1 | 1 |
| [RAG SQLite](../migrations/catalog/baseline.sql) | 3 | 2（1） | 0 | 0 | 0 |

迁移时还要核对实际表定义、主外键、唯一约束、非空及 CHECK 条件。单看表数无法判断版本。特别保留以下行为。

- `username_key` 自动生成，用户名不可修改。改密或改变角色、状态时撤销原登录。文件所有者不可更改。
- 每人最多一个默认模型，每段对话最多一个活动任务，每篇论文最多一个进行中的入库批次。保留 `live_sessions` 视图对回收项的过滤。
- `papers` 与 `ingestions` 相互引用，`chunks` 通过论文与批次联合外键校验归属。保留 SQLite 外键检查、WAL 和需要先获得写锁的 `BEGIN IMMEDIATE` 行为。
- 现有代码有按 `rowid` 选择最新入库批次或回收项的查询。涉及这些表的重建要保留原顺序，或在重建前引入明确的排序字段并对照旧结果。

### 三套独立的迁移历史

当前 [alembic.ini](../alembic.ini) 已配置 `agent`、`catalog`、`retrieval` 三个环境，各有独立版本目录、元数据和库内版本记录。部署时记录三者兼容的版本组合。版本表不计入业务表。[Alembic 多环境说明](https://alembic.sqlalchemy.org/en/latest/cookbook.html#run-multiple-alembic-environments-from-one-ini-file)

迁移环境使用与对应业务库一致的同步驱动。Alembic 的 `env.py` 按环境选取元数据，在独立连接中配置迁移上下文并执行 `context.run_migrations()`。迁移进程退出前释放引擎，避免复用 API 或 Worker 的连接池。

| 遇到的库 | 处理方式 |
| --- | --- |
| 新建空库 | 使用迁移脚本从初始版本依次建表。PostgreSQL 环境检查 pgvector 扩展、索引与实际嵌入维度 |
| 现有 2.0 库，无版本记录 | 先在副本上与冻结的第一阶段结构逐项比对。完全一致才用 `stamp` 标记对应的初始版本，再执行后续升级 |
| 部分结构缺失或存在未知差异 | 列出差异，只暂停受影响库的升级。按来源版本写兼容迁移，保留原数据 |
| 已由 Alembic 管理 | 从当前版本升级到目标版本，重复执行不能重复建表、重复导入或改变已有 ID |

[`stamp` 只登记版本](https://alembic.sqlalchemy.org/en/latest/api/commands.html#alembic.command.stamp)。禁止对未核验的旧库直接标记最新版。初始迁移固定当时的结构，避免引用以后会变化的应用建表常量。合并前逐条审查自动生成的差异，手写视图、触发器等对象的创建与恢复。SQLite 批量重建表时显式补齐未命名的 CHECK 约束，参见 [Alembic 批量迁移说明](https://alembic.sqlalchemy.org/en/latest/batch.html#including-check-constraints)。

[启动流程](../app/main.py) 已将结构升级与业务恢复分开。[迁移命令](../app/db/migrate.py) 先预检两份文件，逐库开启独立事务，复核后再建表或登记版本。普通启动检查两库版本和结构，均通过后再处理中断任务、模型切换和回收站。具体命令见 [README](../README.md)。

- **基线固定。** [Agent 初始修订](../migrations/agent/versions/agent_0001.py) 和 [目录初始修订](../migrations/catalog/versions/catalog_0001.py) 只读取各自的历史 SQL 快照。通过 `sqlite3.complete_statement` 识别完整语句，避免把触发器内部的分号当成语句结束。所有 DDL 与版本写入共用该库的同一个事务。
- **预检保守。** 先在内存库还原快照，再通过 `sqlite_schema` 逐项比对表、索引、视图和触发器。除了统一换行符，定义文本不同也会要求人工核对。状态和升级命令额外执行 `PRAGMA foreign_key_check`。基线拒绝降到空库。
- **后续维护。** 新增修订时保留原快照，按目标库维护新修订及对应的结构校验，更新支持的目标版本并补充旧库升级测试。可以用 `python -m alembic -n agent history` 或 `python -m alembic -n catalog history` 查看历史。升级统一经项目迁移命令传入已检查过的连接。

## 3. 从单篇对话升级到多篇

2C-4C 的字段建议与排队规则见 [15 · 多篇论文的任务范围与批次管理](./15-多篇论文的任务范围与批次管理.md)。会话选择、任务允许的版本、交付给模型的来源和最终引用分别记录。

当前 [新建对话请求](../app/chat/chat_schema.py) 要求一篇论文，`runs`、`model_switches`、`artifacts` 都要求一个非空的 `ingestion_id`。[Agent 证据校验](../app/agents/agent.py) 也只接受当前任务的一对论文与批次。需要一起修改查询、引用、历史消息、模型切换和文件授权。

为保留现有 14 张 SQLite 业务表，首版建议在原表内增加以下信息。下表是字段方案，具体命名待实现时确认。

| 表 | 建议记录 | 使用方式 |
| --- | --- | --- |
| `sessions` | 范围模式 `auto / selected / library`、选中的论文 ID 列表、当前聚焦的论文 | 新会话默认自动。旧单篇会话沿用原论文限制。已删除来源的历史会话继续只读，不能把空 ID 当成访问全库的许可 |
| `runs` | 请求范围、该轮允许的论文和批次配对清单、实际使用的来源 | 范围由后端按登录身份生成，客户端不能直接提供授权批次。原有单批次字段仅作单篇兼容，多篇任务允许为空 |
| `messages`、`runs.result_json`、`run_events` | 消息保留回答，任务结果的每条引用保留论文、批次和切片 ID，事件记录检索范围、实际算法和命中篇数 | 证据链接按每条引用自己的来源打开。事件不携带整本论文库或正文 |
| `model_switches`、`artifacts` | 分别保存摘要依据和文件实际引用的来源清单，多来源时允许旧单批次字段为空 | 摘要只使用当前允许的历史，文件仍按具体版本授权。保留独立文件不会恢复对原论文的访问权 |

清单用带格式版本的 JSON 存储，并由 Pydantic 校验、去重和规范排序。只保存 ID 及必要版本信息。对旧记录仅从当时持久化的字段和引用恢复来源，缺失时注明不可追溯，不能用今天的有效批次补写历史。

缩小范围后重新筛选历史问答，无法确定来源的旧摘要不注入新请求。当前范围外的证据、工具返回和旧文件不能借助历史绕过限制。若选中的论文失效，提示用户调整范围。跨论文对话中一个来源移入回收站后，停用该来源和对应链接，其他有效来源仍可单独使用。删除预览检查实际关联的对话与文件，保留用户逐项选择的权利。

## 4. 一篇论文重新入库时，失败了怎么办

假设批次 A 正在使用，用户发起重建生成批次 B。具体规则见[入库与批次切换设计](./12-入库与批次切换设计.md)。**只有 SQLite 的有效批次指向 B 且 B 已就绪时，用户才能检索到 B。**

| 步骤或中断位置 | 应有行为 |
| --- | --- |
| SQLite 已登记 B，解析或分词失败 | 能复用完整产物时继续，确认基础入库失败时保留 A。外部调用在写事务之外执行 |
| PostgreSQL 正在写 B 的正文和倒排 | 同一事务核对切片 ID、哈希和词频。写入失败则回滚 |
| PostgreSQL 已提交，SQLite 未登记完成 | 重启后先核对实际数据，完整时继续登记，避免提前删除已经提交的数据 |
| B 向量失败 | B 的 BM25 保持就绪。若 A 支持混合检索，默认保留 A，允许重试或用户明确选择切到仅用关键词的 B |
| B 达到切换条件 | 等待 A 已接收的任务结束，后来的任务排队等 B。确认切换后放行，不能把等 B 的任务算作 A 的任务 |
| SQLite 提交结果不明或应答丢失 | 重新查询批次状态。B 已生效则视为成功，状态未知时保留记录等待核对。禁止仅凭客户端超时删除 B |
| 论文被永久删除时 PostgreSQL 不可用 | 保持清理中并安排重试。按归属删除全部批次，确认正文与倒排均已清除，再完成本地记录清理。保留用户选择留下的成果 |

每次重试先检查原批次，已存在的记录必须核对归属及内容。不会重复插入、覆盖其他用户的数据或误清理正在使用的批次。回收站需要联动两个 SQLite 文件时，保留 [ATTACH 的单独事务](../app/files/trash.py)，专用连接用完关闭，防止连接复用时遗留附加库。WAL 下跨文件提交遇到断电仍需[启动核对](../app/files/trash_cleanup.py)，参见 [SQLite 说明](https://www.sqlite.org/lang_attach.html)。

## 5. 实施顺序与验收

| 批次 | 修改范围 | 验收重点 |
| --- | --- | --- |
| 2C-1 已实现 | 冻结两份 SQLite 结构，建立 Alembic 基线、同步引擎和会话工厂。先明确切片写入列名，首批覆盖账号与论文目录读写 | 空库、旧库副本、并发读写、异常回滚、连接释放、触发器和外键检查通过。重复迁移无变化，Qdrant 和现有检索保持原样 |
| 2C-2 已实现 | 增加 PostgreSQL 迁移环境、两张检索表、约束和索引，通过 Psycopg 3 在临时库导入测试样本 | 单批次回滚、重复写入、跨账号拒绝、同篇 BM25 对齐。停库时工作台仍可登录和查看历史 |
| 2C-3 已接入 | 新库直接接入入库、检索、向量补全和批次切换 | 覆盖首次可用、重建不降级、旧任务收尾与新任务排队、重启恢复及回收站联动 |
| 2C-4 | 迁移范围字段与历史数据，联调入口、工具、引用和授权，完成其余存储模块的迁移 | 旧单篇不扩权。复测范围收窄、模型切换及多来源回查。验证 SSE 断线重连、超时重试和后台写入的幂等性，复跑[现有测试](../tests) |

本次对新库接入检索服务，不回填原项目中的论文、BM25 文件或 Qdrant 数据。既有项目与数据保留原状。后续备份应覆盖两份 SQLite、PostgreSQL、本地文件和版本清单，妥善保存加密密钥。

### 2C-1 实现与验证记录

2026-12-16 在 Windows、Python 3.12.10 上使用 SQLAlchemy 2.0.59 和 Alembic 1.20.1。开启工作台浏览器测试后，完整测试共 135 项通过，包含 16 项数据库专项测试与 3 项工作台浏览器测试。两库均使用 `NullPool`，每次操作结束即关闭物理连接。账号与论文目录使用同步会话。模型配置、对话、任务、成果、模型切换和回收站的原生 SQL 暂由同一套引擎提供连接。14 张业务表均已有映射。

[数据库专项测试](../tests/test_db_migrations.py) 的验证范围如下。

| 场景 | 检查内容 |
| --- | --- |
| 新库和旧库副本 | 核对迁移前提取的结构指纹与 ORM 表映射。使用第一阶段结构和模拟数据，通过 SQLite 备份接口创建副本，验证原登录、论文 ID、活动批次和切片内容。重复升级前后数据库主文件字节一致 |
| 拒绝异常库 | 缺触发器、视图、部分索引，出现未知表、列、版本或外键冲突时拒绝升级。已登记版本的库也核对实际结构 |
| 失败恢复 | 在建表过程中注入异常，确认中间对象和版本表一并回滚。重建论文时写入重复切片序号，确认没有残留新切片，原批次仍可读 |
| 并发和连接 | 保持一次读快照并并发提交 4 个写事务，旧快照保持一致。异常会话回滚，原生连接关闭后新请求不继承附加库 |
| 工作台 | 历史消息加载完成后才显示模式选择。修复初次打开对话时，刚选择的研究助手被历史默认值覆盖的问题 |

验证只使用临时库、合成 PDF 和模拟模型，未迁移个人数据，未测试真实外部模型。若需要评估性能，分别记录单请求、并发读取及入库期间读取历史的响应时间、线程和连接等待、锁等待和超时率。检索质量按 2B 的固定样本单独验收。

### 2C-2 实现与验证记录

2026-12-16 开启 `PAPERLENS_TEST_BROWSER=1` 与 `PAPERLENS_TEST_POSTGRES=1` 后完整回归 **149 项通过**，其中 14 项为 PostgreSQL 专项测试。已验证独立迁移、建索引失败时整笔 DDL 回滚、并发幂等写入、BM25 分数与原文件一致、精确和 HNSW 查询计划、停库后登录及查看历史。详见 [PostgreSQL 检索库与验收](./11-PostgreSQL检索库与验收.md)。进入 2C-3 前保留两套 SQLite 结构、BM25 文件和 Qdrant 数据。

### 历史记录

早期同步方案曾用 SQLAlchemy 2.1.10 在临时 SQLite 上验证跨账号访问、异常回滚和连接释放。本次运行依赖以 [requirements.txt](../requirements.txt) 中的固定版本为准。

此前的异步原型仅作历史参考。2026-12-16 使用临时目录中的 SQLAlchemy 2.0.59 和 aiosqlite 0.22.1，按当时两套建表定义创建两份临时 SQLite 文件，开启 WAL 和外键检查。仅映射本次演练涉及的用户与论文部分字段，未使用个人数据。

- 2 个模拟账号各有一篇相同摘要值的论文，20 个协程分别建立会话，按归属读取用户和论文，均只返回预期记录。
- 修改用户名触发原有约束。一次论文标题更新在 `flush` 后、提交前取消，回滚后原值仍可读取，下一次事务可正常提交。两套连接池最后借出连接数均为 0。
