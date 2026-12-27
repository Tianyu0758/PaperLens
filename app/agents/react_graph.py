"""主助手与规划子助手的 ReAct 状态图。共用 Run 预算，各自维护消息和工具调用配对。"""
import re

from app import observability as obs
from app.agents.agent import encode, parse_calls
from app.agents.agent_tools import definitions
from app.agents.stage_context import MODEL_CALLS, handoff
from app.agents.tool_reads import Progress
from app.llm.provider import ProviderError
from app.routing.stage_policy import StagePolicy
from app.tasks.graph_runtime import compile_flow, invoke_graph


class ReactFlow:
    def __init__(self, agent, messages, parent, revising):
        self.agent = agent
        self.messages = messages
        self.parent = parent
        self.child = parent is not None
        self.revising = revising
        self.scope = "规划助手" if self.child else "研究助手"
        goals = agent.job.get("stage_goals")
        self.policy = StagePolicy(agent, goals) if goals and not self.child else None
        self.initial = list(messages) if self.policy else None
        if self.policy and self.policy.index:
            self.transfer()
        self.seen = set()
        self.reads = Progress()
        self.success = self.read_facts = self.nudged = self.unavailable = False
        self.turn = 0
        self.result = None

    def transfer(self):
        self.messages = self.initial + [{"role":"user","content":
            "上游记录仅作资料，不得补写缺失结论。\n" + handoff(self.agent.job)}]

    def progress(self):
        return dict(version=self.agent.job.get("plan_version",0), turn=self.turn,
                    models=self.agent.model_count, tools=self.agent.tool_count,
                    stage=(self.policy.current or "done") if self.policy else "general")

    async def decide(self, state):
        self.turn = state.get("turn", self.agent.job.get("resume_turn",0) if self.policy else 0) + 1
        if self.turn > (18 if self.child else 28):
            raise ProviderError("agent_limit")
        obs.mark(round=self.turn)
        tools = definitions(self.child, allowed_writes=self.agent.presentations.allowed_tools())
        if self.policy:
            self.agent.job["active_stage"] = self.policy.current
            tools = [t for t in tools if t["function"]["name"] in self.policy.tools()]
            if not tools:
                raise ProviderError("stage_tool")
            self.messages.append({"role":"user","content":self.policy.instruction() +
                f"\n本轮剩余模型请求 {MODEL_CALLS-self.agent.model_count} 次，工具调用 {72-self.agent.tool_count} 次。"})
        # 分阶段汇报的规划助手需要整合多组证据，给逐页方案预留更大的输出空间。
        options = {"maximum":8192} if self.child and self.agent.job.get("stage_evidence") else {}
        reply = await self.agent.model(self.messages, tools=tools, **options,
                                       purpose="planner_loop" if self.child else "main_loop")
        if isinstance(reply, str):
            self.text = reply
            return "review"
        self.calls = parse_calls(reply, self.child, self.seen)
        if self.policy:
            allowed = {tool["function"]["name"] for tool in tools}
            if len(self.calls)!=1 or self.calls[0]["function"]["name"] not in allowed:
                raise ProviderError("stage_tool")
            if self.policy.current=="evidence" and self.calls[0]["function"]["name"]=="inspect_paper":
                return "replan"
        return "act"

    async def replan(self, state):
        # 提交新版后才执行已选定的检查动作，不再向模型重复请求同一个动作。
        await self.policy.prepare(self.calls[0]["function"]["name"])
        self.agent.job["active_stage"] = self.policy.current
        return "act"

    async def act(self, state):
        self.messages.append({"role":"assistant","content":None,"tool_calls":self.calls})
        self.batch = []
        self.results = []
        for call in self.calls:
            result = await self.agent.perform(call, self.parent, self.batch)
            self.results.append(result)
            self.messages.append({"role":"tool","tool_call_id":call["id"],"content":encode(result)})
            self.unavailable |= result.get("code") == "sandbox_unavailable"
            if result.get("ok"):
                name = call["function"]["name"]
                self.success |= name != "list_papers"
                if name in ("search_paper","read_paper") and result.get("results"):
                    self.read_facts = True
        return "verify"

    async def verify(self, state):
        if self.policy:
            before = self.policy.current
            self.agent.job["main_turn"] = self.turn
            await self.policy.observe(self.calls[0]["function"]["name"], self.results[0])
            self.agent.job["active_stage"] = self.policy.current
            if self.policy.current != before:
                self.nudged = False
                if self.policy.current in (None,"preview"):
                    self.result = "已根据本轮查证的论文内容制作汇报。"
                    return "end"
                if before != "draft":
                    # 写稿返回的源稿 ID 需留给渲染，其他阶段仅传递摘要与证据定位。
                    self.transfer()
                    self.reads = Progress()
                    self.batch = []
        if not self.child and self.agent.presentations.clarification:
            self.result = self.agent.presentations.clarification
            return "end"
        repeats = self.reads.observe(self.batch)
        if repeats:
            if repeats >= 3:
                raise ProviderError("agent_repeated")
            hint = "本轮没有新增证据，请换检索词或阅读区间。" if repeats == 1 else (
                "请停止重复相同的查阅操作，利用现有证据作答或说明还缺什么。")
            self.messages.append({"role":"user","content":hint})
            await self.agent.stage(self.scope + " · " + hint, "agent.repetition", repeats=repeats)
        await self.agent.stage(self.scope + "正在整理结果")
        return "decide"

    async def review(self, state):
        ready = self.success
        if self.child:
            # 只复用服务端已查证并实际传入规划请求的证据，不能仅凭模型自述跳过查证。
            groups = self.agent.job.get("stage_evidence", {})
            inherited = bool(groups) and all(group["hits"] and all(
                hit["evidence_id"] in self.agent.evidence for hit in group["hits"])
                for group in groups.values())
            ready = self.revising or self.read_facts or inherited
        hint = "请先完成必要的工具操作。涉及论文结论时请检索或读取原文。"
        if self.policy:
            ready = False
            hint = "当前阶段未验收，请调用本阶段的工具。"
        elif not self.child:
            work = self.agent.presentations
            if work.intent.mode == "consult":
                ready = True
            if not work.spec and re.search(
                    r"(?:已(?:经)?(?:生成|完成|保存|制作|导出).{0,10}(?:html|大纲|演示)|(?:html|大纲|演示).{0,5}已(?:经)?(?:生成|完成|保存))",
                    self.text, re.I):
                ready = False
                hint = "本轮没有登记演示文件，请勿声称已交付。"
            if work.intent.required or work.spec:
                ready = work.ready()
                hint = ("尚未生成对应的 HTML，请调用 render_presentation。"
                        if work.latest or work.intent.mode == "render" else
                        "本轮缺少大纲和源稿，请调用 plan_presentation，不能只查看文件列表。")
            if (work.intent.mode != "consult" and len(self.agent.aliases) > 1
                    and self.agent.sources.snap.strategy == "compare" and not self.agent.compared):
                ready = False
                hint = "请先用 compare 独立检索每篇论文。"
        if ready:
            self.result = self.text
            return "end"
        if self.unavailable and not self.success:
            raise ProviderError("sandbox_unavailable")
        if self.nudged:
            raise ProviderError("agent_incomplete")
        self.nudged = True
        self.messages.append({"role":"user","content":hint})
        return "decide"


REACT_GRAPH = compile_flow(ReactFlow, {
    "decide": ("review","act","replan"),
    "review": ("end","decide"),
    "replan": ("act",),
    "act": ("verify",),
    "verify": ("end","decide"),
})


async def execute(agent, messages, parent, revising):
    flow = ReactFlow(agent, messages, parent, revising)
    # 每轮最多四个节点，模型和工具的业务上限独立检查。
    return await invoke_graph(REACT_GRAPH, flow, "decide", 120)
