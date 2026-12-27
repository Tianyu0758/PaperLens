# 4A · LangGraph 正式执行编排

工作台仍然使用一个对话入口。Redis Worker 和本地执行器都经由 ChatService.answer 进入任务图。两个图按进程编译，调用时传入独立的运行上下文。运行依赖已列入 requirements.txt，已有虚拟环境可在项目根目录运行以下命令更新。

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
```

## 任务图

```mermaid
flowchart TD
    A[领取任务并检查执行权] --> B[route 识别目标]
    B --> C[plan 建立或复用计划]
    C --> D[context 准备上下文]
    C --> E[report 查询或澄清]
    C --> F[clear 清除演示要求]
    C --> G[recover 复核已登记的演示]
    D --> H[retrieve 论文检索]
    H --> I[compose 组织引用并回答]
    H --> J[missing 说明证据不足]
    D --> K[research 研究与汇报]
    E & F & G & I & J & K --> L[deliver 检查回复]
    L --> M[复查执行权并事务提交]
```

[任务图](../app/tasks/execution_graph.py)只负责领取后的业务编排。外部调度器仍处理投递、续约与接管。[对话服务](../app/chat/chat_service.py)保留超时、取消、计费结算和最终写入。确认已有稿件时走指定版本渲染，跳过历史摘要与模型决策。

## ReAct 图

```mermaid
flowchart LR
    A[decide 模型决定动作] --> B[act 执行工具]
    A --> C[review 核对文字答复]
    A --> D[replan 调整阶段]
    D --> B
    B --> E[verify 验收观察结果]
    E -->|补查或下一阶段| A
    C -->|尚未完成| A
    C -->|可交付| F[退出循环]
    E -->|阶段已完成| F
```

[主助手和规划子助手](../app/agents/react_graph.py)共用同一张 ReAct 图。每次调用有自己的消息、工具调用 ID 和重复检测记录。主助手最多 28 轮，单个子循环最多 18 轮，共享本轮 48 次模型请求与 72 次工具调用。结构化汇报每轮只允许调用当阶段的一个工具。HTML 的最终检查仍由演示服务兜底。

以先查证方法再写大纲为例。直接检索两次均未取得证据，模型提出先读结构。replan 在当前租约和版本有效时将计划从 V1 更新为 V2，act 直接执行已选好的结构读取，verify 验收后回到原先的查证阶段。模型无需为刚才的动作再次决策。仅换词不新增版本。独立计算和交付形式的变更仍由相应业务工具登记。

## 状态和恢复边界

- [图运行时](../app/tasks/graph_runtime.py)限制每个节点可用的出口。图状态只包含下一节点、阶段代号、计划版本、轮数和调用计数。对话、工具输入输出、凭证和文件对象保留在当前调用的运行上下文。图调用关闭 LangSmith 自动追踪，保留项目已有的观测流程。
- 4B 已将[独立 Worker 的检查点](./74-图检查点持久化.md)写入 PostgreSQL。进程退出后，内存里的图上下文会丢失。原有数据库仍按已结算的路由决定、已登记的 HTML 和检查报告判断可恢复的动作。计费不明时暂停，不能仅根据图的下一节点重发请求。
- 后续实现阶段恢复时，需要通过获准的来源和结果引用重建运行上下文，再核对调用台账、执行权与计划版本。仅给图挂上 Saver 无法恢复进程内的文件对象和工具结果。

## 验证

[执行图用例](../tests/test_execution_graph.py)覆盖并发分支、敏感字段隔离、取消、未知请求不重发与轮数上限。[阶段用例](../tests/test_stage_execution.py)检查实际节点和版本顺序。[Worker 用例](../tests/test_research_streams.py)模拟独立进程退出和接管。集成测试使用脚本化模型，不能作为真实模型效果的证据。
