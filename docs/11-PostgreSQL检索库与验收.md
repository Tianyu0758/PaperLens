# PaperLens 2.0 · PostgreSQL 检索库与验收

**2C-3 已接入工作台的单篇论文功能。** 登录、历史消息与独立文件不要求 PostgreSQL 在线。检索库不导入旧论文。本页命令在项目根目录使用 PowerShell 执行。

## 1. 先跑一次隔离测试

需要 Docker Desktop 的 Linux 容器环境和 Python 3.12。当前电脑已安装依赖。若换电脑，先按 [README](../README.md) 创建虚拟环境。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
docker pull pgvector/pgvector:pg17
$env:PAPERLENS_TEST_POSTGRES = "1"
.\.venv\Scripts\python.exe -m pytest tests/test_retrieval_postgres.py -q -s
Remove-Item Env:PAPERLENS_TEST_POSTGRES
```

[测试夹具](../tests/pg_fixture.py) 启动临时容器，随机生成密码，只在本机随机端口监听。测试使用临时环境变量，结束后关闭自建容器。测试数据均为合成数据。运行这组测试无需创建持久数据库或提供个人模型 Key。

## 2. 自己查看一套可保留的检索库

在工作台上传、阅读和检索论文前，需要准备这套检索库。[Compose 配置](../compose.retrieval.yaml) 使用独立数据卷，仅绑定本机回环地址。账号与数据库都叫 `paperlens`。该账号负责本地初始化及建扩展，仅用于本机开发。上线前要区分迁移账号和运行账号。

在 PowerShell 输入新的本机开发库密码并自行保管。下面的写法避免把明文密码直接写入命令历史，终端环境变量中仍会包含密码。

```powershell
$secret = Read-Host "输入本机 PaperLens 检索库密码" -AsSecureString
$env:PAPERLENS_PG_PASSWORD = [System.Net.NetworkCredential]::new("", $secret).Password
$env:PAPERLENS_PG_PORT = "25432"
docker compose -f compose.retrieval.yaml up -d --wait
.\.venv\Scripts\python.exe -m app.db.migrate status --database retrieval
.\.venv\Scripts\python.exe -m app.db.migrate upgrade --database retrieval
.\.venv\Scripts\python.exe -m app.db.migrate status --database retrieval
```

首次初始化之前应显示 `empty`，升级后显示 `retrieval_0001`。已有卷再次启动时使用原密码。修改环境变量不会自动改掉数据库中的账号密码。端口冲突时可改 `PAPERLENS_PG_PORT`，客户端和 Compose 应使用同一终端中的配置。

下面两条命令分别查看扩展版本及检索库各对象的结构。第二条也展示列、约束和索引。

```powershell
docker compose -f compose.retrieval.yaml exec retrieval psql -U paperlens -d paperlens -c "SELECT extversion FROM pg_extension WHERE extname='vector'"
docker compose -f compose.retrieval.yaml exec retrieval psql -U paperlens -d paperlens -c "\d paperlens_retrieval.*"
```

使用后可停止容器并保留数据卷。日后重新打开 PowerShell 时先按前面步骤输入原密码。不要将密码、容器环境变量或数据库文件放进仓库。

```powershell
docker compose -f compose.retrieval.yaml stop
Remove-Item Env:PAPERLENS_PG_PASSWORD
Remove-Variable secret
```

## 3. 数据怎么流动

| 步骤 | 实现 | 重要边界 |
| --- | --- | --- |
| 升级 | [独立迁移入口](../app/db/postgres.py) 和 [固定初始修订](../migrations/retrieval/versions/retrieval_0001.py) | 在 `paperlens_retrieval` 命名空间创建两张业务表和一张版本表。安装位于 `public` 的 vector 扩展。版本不兼容、索引缺失或列定义异常会停止升级。SQLite 命令保持独立 |
| 准备 | [切片和分词](../app/rag/indexes.py) | 入库前沿用原分词规则，计算切片长度、每个不同词项的词频。向量按 float32 校验，全批次模型和维度一致。无向量批次的三个嵌入字段一起为空 |
| 写入 | [两张 ORM 表](../app/db/models/retrieval.py) 与 [检索仓库](../app/rag/retrieval_store.py) | 同一批次用数据库事务锁串行处理。正文每组最多 128 行，倒排每组最多 3,000 行，分组在同一事务内提交。逐项核对 ID、归属、文本、长度、向量与词频。重复提交完全一致的数据返回 `False`，冲突时回滚 |
| 检索 | `sparse`、`dense`、`contents` | 上层提供已核验账号与论文、批次配对。两路各取最多 50 条。按候选顺序批量读取原文，缺失或超出范围时拒绝整批返回 |
| 清理 | `delete_batch` | 仅删除指定账号、论文、批次下的正文。倒排记录通过联合外键级联删除。上层需先确认批次可以清理 |

### 为什么同时保留精确检索和 HNSW

单篇论文和小范围查询按余弦距离精确排序。多篇全库查询显式传入 `library=True`，当嵌入模型为 `Qwen/Qwen3-Embedding-0.6B` 且向量为 1024 维时，优先采用 [pgvector 的部分表达式索引](https://github.com/pgvector/pgvector#can-i-store-vectors-with-different-dimensions-in-the-same-column)。此处是已配置的索引规格，真实嵌入服务仍需核实实际输出。其他规格限定同模型、同维度后精确检索，返回 `no_matching_index`。

近似查询启用 [迭代扫描](https://github.com/pgvector/pgvector#iterative-index-scans)，本次事务中设置 `ef_search=100` 和 `strict_order`。候选不足时，在同一个读快照内检查是否确有更多合格切片。如果有，按原范围重新精确检索，标记 `insufficient_candidates`。返回的 `hnsw_preferred` 表示查询策略，具体使用哪种索引由 PostgreSQL 优化器决定。实际索引以查询计划为准。

BM25 的总切片数和平均长度包括当前范围内未命中查询词的切片。每个查询词只计一次，按范围计算文档频率。沿用 k1 = 1.2、b = 0.75，按分数降序、切片 ID 升序返回。章节限制同时影响候选和统计量。

## 4. 2026-12-16 验收记录

Windows、Python 3.12.10、SQLAlchemy 2.0.59、Psycopg 3.3.10、PostgreSQL 17.12、pgvector 服务端扩展 1.0.0、Python 包 pgvector 0.5.1。14 项 PostgreSQL 专项测试全部通过，完整回归共 149 项通过。测试代码见 [test_retrieval_postgres.py](../tests/test_retrieval_postgres.py)。

| 检查项 | 验收方式与结果 |
| --- | --- |
| 安装与重启 | 用独立 Compose 项目和临时数据卷跑通建库、升级、停服和重启。重启后版本仍为 `retrieval_0001`。另注入建索引中断，确认整个新建命名空间与版本记录回滚，重试成功 |
| 重试与回滚 | 同批次 4 个并发请求只有 1 个实际写入。注入第二组倒排写入中断后，两表都没有该账号的残留数据。重复提交变更后的正文、向量或 ID 集合会被拒绝 |
| 数据隔离 | 混入其他账号的批次被拒绝。互换论文或批次 ID 无结果，清理旧批次不影响另一账号和新批次 |
| 关键词 | 8 条合成切片。单篇和两篇合并各用 3 种章节范围、4 种查询，共 24 组。与原文件版 BM25 的 ID 顺序一致，分数在相对与绝对容差 `1e-12` 内一致 |
| 稠密检索 | 小样本精确结果与 Python 余弦基准逐项对照。另生成两篇共 3,000 个 1024 维合成向量，执行 `EXPLAIN ANALYZE`。单篇使用 `ix_content_section` 过滤后排序，多篇查询实际使用 `ix_content_qwen_1024_cosine`。候选不足另用受控截断模拟，确认精确回退不扩大范围 |
| 停库 | 真实停止临时 PostgreSQL 后，用同一份临时 SQLite 重新启动工作台、登录和读取原有问答，均成功 |

**结果边界**　上述样本验证实现和查询计划。尚未对真实论文测算 HNSW 召回率、P95 延迟或相对 Qdrant 的速度。2C-3 的入库、向量补全、排队、恢复与清理详见[批次切换验收](./12-入库与批次切换设计.md)。单篇查询走精确检索。
