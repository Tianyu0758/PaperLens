# PaperLens 2.0｜4C 合成会话与 Langfuse Cloud 联调

**2026-12-20 · 东京区已提交并回读验证**　仅运行固定的双轮测试。日常工作台没有注册云端导出器，启动时无需密钥。当前结果见第 4 节。

## 1　创建测试项目

1. 打开[东京区入口](https://jp.cloud.langfuse.com)，登录后留在注册时选择的区域。首次进入若要求创建组织，选择 **Create Organization**，名称可填 `PaperLens`，选择免费 **Hobby**。已有个人组织可以直接进入。
2. 在组织首页的 **Projects** 旁点击 **New Project** 或 **Create Project**。如果已进入示例项目，点击左上角组织名右侧的项目下拉框，选 **New Project**。参见[官方项目菜单示意](https://langfuse.com/changelog/2024-08-13-organizations)。
3. 项目名填 **PaperLens-4C**，点击 **Create**。这是普通的独立空项目。初次引导中的 SDK 安装、邀请成员和导入示例均可跳过。
4. 检查左上角项目名，在**项目级** Settings → API Keys 中点击 **Create new API keys**。名称可填 `paperlens-synthetic`，有权限选项时选 **Developer**，便于同时提交和回读。不要使用组织级密钥。参见[创建项目密钥](https://langfuse.com/faq/all/where-are-langfuse-api-keys)和[权限说明](https://langfuse.com/docs/administration/rbac#api-keys)。
5. 暂时保留弹窗，Secret Key 只完整展示一次。不要将它发到聊天中，也不要放入代码、命令行参数、截图或版本库。准备好浏览器地址栏里含 `/project/项目ID` 的完整网址。

## 2　本机录入和验证

在 Windows PowerShell 中运行。依次粘贴项目网址、`pk-lf-` 开头的 Public Key 和对应的 `sk-lf-` 开头的 Secret Key。最后一项不显示字符，粘贴一次后按回车即可。

```powershell
# 在 PaperLens2.0 项目根目录执行。
.\.venv\Scripts\python.exe -B -m tests.langfuse_4c.auth
```

[本机录入程序](../tests/langfuse_4c/auth.py)只在当前 Windows 账号下用 DPAPI 加密保存，位置为 `%LOCALAPPDATA%\PaperLens\langfuse-4c.dpapi`。该文件在项目以外。当前支持东京、美国和欧洲的官方域名。项目 ID 从页面地址提取，用来核对目标项目。当前请求按[东京区接口规范](https://jp.cloud.langfuse.com/generated/api/openapi.yml)使用 HTTPS Basic Auth，用户名是项目 Public Key，密码是配对的 Secret Key。再次运行可按提示替换配置。旧录入程序只存了 Secret Key 时，可运行 `.\.venv\Scripts\python.exe -B -m tests.langfuse_4c.auth --public-key` 补录。

| 目的 | 运行命令 | 访问范围 |
| --- | --- | --- |
| 本地演练 | `.\.venv\Scripts\python.exe -B -m tests.langfuse_4c` | 不读凭据，不访问云端。需要 Docker Desktop 和本机 pgvector 镜像 |
| 校验项目 | `.\.venv\Scripts\python.exe -B -m tests.langfuse_4c --check` | 只读项目，核对项目 ID 和名称 |
| 生成并提交一批 | `.\.venv\Scripts\python.exe -B -m tests.langfuse_4c --send` | 只提交本次新生成的两轮合成任务，随后回读。本命令每执行一次都会生成新的一批 |
| 仅核对上一次提交 | `.\.venv\Scripts\python.exe -B -m tests.langfuse_4c --verify` | 仅 GET，不重复执行任务、提交观测或调用模型 |

**如果提交后超时，先使用 `--verify`。** 服务端可能已经接收。程序把最近一次尝试的核对清单保存在凭据同目录的 `langfuse-4c-receipt.json`。内容仅含本批随机标识、固定步骤、查询时间窗和计量基线，不保存请求体或密钥。清单仅供回读，无法用来重发任务。

## 3　怎样看云端结果

打开专用项目，进入 **Tracing / Traces**，在环境筛选中选 `paperlens-synthetic`，时间范围覆盖刚才的测试。查看下列两条 Trace，切到 **Sessions** 可按同一个随机会话代号查找。

| Trace 名称 | 操作 | 本地节点 | 模拟模型请求 | 工具调用 |
| --- | --- | ---: | ---: | ---: |
| PaperLens-4C-01-outline | 生成两页大纲和源稿，展开规划工具查看子助手 | 22 | 9 | 6 |
| PaperLens-4C-02-qa | 同会话继续提问，核对检索和最终回答 | 5 | 1 | 1 |

[合成脚本](../tests/langfuse_4c/synthetic.py)只在临时目录和临时 PostgreSQL 容器运行，替换模型 HTTP 出口。每次模拟输入 17、输出 4，十次合计 **210 个模拟 Token**，不能推算真实费用。基于本批 2 条 Trace 和 27 个观测节点，预计为 29 个计量单位，实际增量需通过[项目用量明细](https://langfuse.com/docs/administration/billable-units)核对。

[序列化代码](../tests/langfuse_4c/wire.py)只允许完整的指定样例。只输出不透明标识、固定名称、状态、时间、计数、布尔标记和模拟用量。输入输出栏预期为空。没有论文、提问、回复、工具参数、模型地址、原始账号 ID 或密钥。密钥仅用于官方域名的认证请求头。

[发送程序](../tests/langfuse_4c/cloud.py)采用官方支持的 [OTLP/HTTP JSON](https://langfuse.com/integrations/native/opentelemetry)，复用 httpx。业务任务全部结束后才允许在独立测试进程投递。队列最多容纳一整批，满载时拒绝新批次。单次提交，遇到重定向、超时、权限异常或部分拒收均不自动重发。使用[项目 API](https://langfuse.com/docs/api-and-data-platform/features/public-api)按本次 Trace ID 回读，核对所属项目、会话、环境、节点、父子关系、空输入输出和模拟用量。在固定时间窗内用 [Metrics API](https://langfuse.com/docs/metrics/features/metrics-api)比较发送前后单位数，统计延迟或其他并发任务可能影响差值。

## 4　验收记录

- 本地演练已得到 1 个会话、2 条 Trace、27 个节点、10 次模拟模型调用、7 次工具调用。其中一次论文检索命中缓存。
- **48 项测试通过**，包括 18 项 [4C 专项测试](../tests/test_langfuse_4c.py)和 30 项 4B 回归测试。传输层使用假凭据和 HTTP 替身。覆盖凭据加密往返、项目不匹配、敏感字段拒收、队列满、断网、重定向、部分拒收、回读延迟和重启后仅查询。跨进程接管单独见 [4B 实测](./33-Agent本地观测与接管验收.md)。
- **云端已验证。** 东京区的专用项目只提交一批，随后调用 Observations API v2 回读。两个 Trace 同属一个会话，22 + 5 个节点的名称、类型、父子关系、环境和合成标记均匹配，缓存命中 1 次，10 个模拟模型节点合计 210 个模拟 Token。输入、输出和用户标识为空。再次单独运行 `--verify`，结果一致。
- **用量对照。** Metrics API 在同一时间窗、同一测试环境下，从 0 增至 29 个单位。其中 2 条 Trace 和 27 个 Observation，和发送前的估算一致。只读复核后仍为 29。该数字是 Langfuse 计量单位，模型没有产生实际推理费用。
- **401 排查记录。** 第一次校验时，隐藏输入框里同一份 Secret Key 被重复粘贴了 5 次，且旧录入程序没有保存 Public Key。补录配对的 Public Key，核实录入内容完全重复后合并为一份，项目校验通过。现有脚本只合并完全相同的重复项，遇到多段不同密钥会拒绝写入。

```powershell
$env:PAPERLENS_TEST_POSTGRES = "1"
$env:PAPERLENS_TEST_REDIS = "1"
.\.venv\Scripts\python.exe -B -m pytest -q tests/test_langfuse_4c.py tests/test_observability.py tests/test_observability_flows.py tests/test_observability_recovery.py
```

测试结束后，如不再使用，建议在项目 Settings → API Keys 撤销该测试密钥，按需清理测试记录。免费版的历史访问窗口和数据删除是两个独立设置，参见[官方保留规则](https://langfuse.com/faq/all/data-access-vs-data-retention)。
