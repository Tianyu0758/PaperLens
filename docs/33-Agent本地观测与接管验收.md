# PaperLens 2.0｜4B 本地调用树与中断接管验收

**2026-12-19 至 12-20 · 本地合成测试**　验证一轮任务如何从接单走到交付，以及进程突然退出后能否识别已经做过的工作。默认工作台关闭采集。没有接入 Langfuse，没有发送真实模型请求，未使用个人论文或开发数据库。

## 1　先看一棵调用树

在 `PaperLens2.0` 目录打开 PowerShell。已安装项目测试依赖并启动 Docker Desktop 后，运行下面三行，查看一次成功生成大纲的实际调用顺序。测试会启动并清理临时 PostgreSQL 容器，不需要手动启动工作台。

```powershell
# 在 PaperLens2.0 项目根目录执行。
$env:PAPERLENS_TEST_POSTGRES = "1"
.\.venv\Scripts\python.exe -B -m pytest -q -s "tests/test_observability_flows.py::test_outline_tree_and_repair[False]"
```

下方是一次输出。每一层缩进代表上一步调用的子步骤。具体耗时会随机器负载改变，模拟模型的耗时不能代表真实 API 的速度。

```text
admission/agent ok 11.1 ms
  execution/agent completed 640.5 ms epoch=1 wait_ms=6
    agent/main ok 591.9 ms
      generation/main_loop ok 0.3 ms reply=tools usage_state=missing
      tool/search_paper ok 81.6 ms cache_hit=False
        retrieval/single ok 22.3 ms
      generation/main_loop ok 0.5 ms reply=tools usage_state=missing
      tool/list_artifacts ok 25.2 ms
      generation/main_loop ok 0.5 ms reply=tools usage_state=missing
      tool/plan_presentation ok 403.8 ms
        agent/planner ok 283.3 ms
          generation/planner_loop ok 0.2 ms reply=tools usage_state=missing
          tool/inspect_paper ok 113.7 ms cache_hit=False
          generation/planner_loop ok 0.2 ms reply=tools usage_state=missing
          tool/search_paper ok 51.8 ms cache_hit=True
          generation/planner_loop ok 0.2 ms reply=tools usage_state=missing
          tool/read_paper ok 51.8 ms cache_hit=False
          generation/planner_loop ok 0.3 ms reply=text usage_state=missing
        generation/plan_json ok 0.1 ms reply=text usage_state=missing
        presentation/validate ok 0.2 ms
        presentation/save ok 35.7 ms
      generation/main_loop ok 0.3 ms reply=text usage_state=missing
```

- **9 次模型调用。** 主助手 4 次、规划助手 4 次、生成 JSON 源稿 1 次。源稿生成在子助手退出后执行，仍属于规划工具。
- **6 次工具调用。** 主、子助手各 3 次。第二次搜索命中缓存，能看到工具节点，下面没有第二次底层检索。父节点耗时包括子步骤，不能把整棵树的耗时相加。
- **22 个本地节点。** 接单和执行 2 个、助手 2 个、模型 9 个、工具 6 个、底层检索 1 个、校验和保存 2 个。与[4A 的基础估算](./32-Langfuse部署选择与联调范围.md)相比多记录了检索、校验和保存。云端计量还要另行核对。
- **Token 未知。** 该大纲脚本没有模拟服务商用量，9 次都标为 `missing`，已知总量为 `None`。另用带用量的合成响应验证计算规则。

## 2　用什么结果判断通过

| 场景 | 验证结果 |
| --- | --- |
| 首次源稿故意返回错误 JSON | 调用由 9 次增至 10 次。两次校验，一次失败、一次通过，只保存一版源稿与大纲 |
| 两账号并发、其中一个账号继续追问 | 2 个观测会话、3 条 Trace。追问首次检索为空，补关键词再查。共 4 次模拟请求，每次输入 17、输出 4，合计 84 个模拟 Token |
| 历史压缩后仍找不到证据 | 记录一次压缩和一次补关键词。两次检索均为空，说明缺少证据，未调用回答生成 |
| 比较两篇论文 | 1 次检索工具下有 1 个汇总节点和 2 个单篇检索节点，两篇均返回引用 |
| 工具参数无效、检查发现版面问题 | 前者标记参数拒绝。后者同时标记检查执行成功、演示需要修改 |
| HTTP 402、发送后超时、发出前阻止 | 402 记录受控错误码。超时用量未知。能确认未发出的请求单列，不加入用量覆盖率分母 |
| 禁用、容量用尽、收集器抛错 | 相同问答均返回相同答案，模型各调用 1 次。满载与异常分别记录缺失，不重试业务 |
| 33 个向量输入和一次重排 | 用模拟 HTTP 验证两个向量批次大小分别为 32、1，重排单列。未调用真实嵌入或重排服务 |

**用量演算。** 8 次完整用量各为 1,000 输入、200 输出，另 1 次仅返回总量 123。已知总量为 9,723，输入输出均已知的比例是 8/9，总量已知比例是 9/9。缓存和推理 Token 已含在原始输入输出中，单独展示，不能再加一次。重复提交同一批观测记录，汇总结果不变。若信息冲突，标记冲突并排除不可信总量。未估算金额。

## 3　进程突然退出时怎么办

在临时 Redis Streams、PostgreSQL 和 SQLite 中启动两个先后运行的独立 Worker。第一个进程在指定位置强制退出，测试将临时任务租约设为过期，第二个进程领取后接管。模型与浏览器检查用替身，HTML、源稿和报告走真实本地文件流程。

| 第一次中断的位置 | 接管后怎么做 | 新增模型请求 | 接管后新增成功检查 | 缺失父节点 |
| --- | --- | ---: | ---: | ---: |
| HTML 已保存，检查刚开始 | 核对版本与来源，再补一次检查 | 0 | 1 | 0 |
| 报告已登记，外层调用还没结束 | 核对报告对应的 HTML，复用已有报告 | 0 | 0 | 0 |

每个场景都是 **1 条 Trace、2 次执行、9 次模拟模型请求**。首次执行没有结束记录，保留未知状态。第二次执行提交成功。两种场景中，整轮都只完成一次检查。

第一次只在步骤结束时采集，两个场景分别发现 7 和 8 个节点找不到父节点。改为开始就登记、结束时用同一标识更新，重跑后两组缺失父节点均为 0。首次退出仍有未结束步骤，汇总会保留 `incomplete=True`。业务成功和观测完整性单独判断。

## 4　代码在哪里

| 入口 | 本轮实现 |
| --- | --- |
| [本地收集器](../app/observability/local.py) | 显式传入 `create_app(..., observations=MemoryCollector())` 才启用。默认最多保留 4,096 个节点。只允许固定名称、枚举、布尔值与受限整数。按任务切换上下文，退出时恢复 |
| [任务入口](../app/chat/chat_service.py)与[事务收尾](../app/chat/chat_store.py) | 接单提交后发布根节点，领取后开始执行。提交结果成功后再记录终态。普通问答单独记录首次检索与补查 |
| [模型响应](../app/llm/provider.py)与[用量汇总](../app/observability/usage.py) | 请求出口只统计一次。先读允许的顶层用量，再校验消息，保持原有返回格式。按追踪与节点标识合并重复记录 |
| [助手](../app/agents/agent.py)与[演示](../app/presentation/presentation_service.py) | 区分主助手、子助手、规划工具、源稿纠错、保存、渲染与检查。恢复时直接记录已有报告复用或补检 |
| [单篇](../app/rag/service.py)、[多篇](../app/rag/library_search.py)与[模型批次](../app/rag/processing.py) | 只记录实际执行的检索、向量及重排批次。工具缓存命中时没有重复检索节点 |
| [调用树打印](../app/observability/tree.py) | 对收集器调用 `snapshot()` 后交给 `format_tree`。用单调时钟计算耗时，并在同一进程内保持相邻步骤的顺序 |

**与原设计的差异。** [4A 讨论稿](./30-Trace上下文与跨进程追踪.md)提出过给 runs 加两个字段。4B 使用每次测试随机生成的命名空间，根据同一个任务 ID 得到稳定的追踪和接单节点代号。测试 API 与 Worker 显式共享这个命名空间，业务标识不写入观测记录。未新增数据库字段，Redis 消息仍为四项。普通内存收集器退出后不会保留历史。只有[跨进程测试替身](../tests/research_worker_fixture.py)会在 pytest 临时目录写入脱敏节点，方便模拟进程崩溃后核对。换命名空间后不能自动关联旧任务。

## 5　重新验收

```powershell
# 只跑离线测试，无需启动 Docker
.\.venv\Scripts\python.exe -B -m pytest -q tests/test_observability.py

# 使用 Docker Desktop 一次性容器，包含上面的离线测试
$env:PAPERLENS_TEST_POSTGRES = "1"
$env:PAPERLENS_TEST_REDIS = "1"
.\.venv\Scripts\python.exe -B -m pytest -q -s tests/test_observability.py tests/test_observability_flows.py tests/test_observability_recovery.py
```

测试入口包括[用量与并发](../tests/test_observability.py)、[工作台任务](../tests/test_observability_flows.py)和[中断接管](../tests/test_observability_recovery.py)。

本轮完整回归在开启 PostgreSQL、Redis、浏览器测试后，当次收集的 **248 项全部通过**。随后补充 4 个业务场景和 1 个用量冲突用例，修正相邻事件的显示顺序，再跑 **30 项专项测试全部通过**，包括 17 项离线测试、11 项工作台任务测试、2 项独立 Worker 接管测试。两次结果有重叠，不累加为独立测试数量。

**后续进展。** 4B 只验证本地实现。其后的 [4C 合成测试项目](./34-Langfuse云端联调手册.md)已完成一批云端回读和用量核对，未测量真实模型费用。
