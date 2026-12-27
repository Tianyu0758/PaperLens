"""正式 Worker 和本地执行器共用的单轮任务图。领取、超时和最终事务仍由 ChatService 管理。"""
import asyncio
import json

from app import observability as obs
from app.agents.agent import ResearchAgent
from app.chat import working_memory
from app.llm.provider import ProviderError
from app.routing.worker import route
from app.tasks import plans
from app.tasks.graph_runtime import compile_flow, invoke_graph


class RunFlow:
    def __init__(self, service, job):
        self.service, self.job = service, job
        self.decision = self.agent = self.result = None
        self.history = []

    def progress(self):
        return {"version":self.job.get("plan_version",0)}

    async def route(self, state):
        await asyncio.to_thread(self.service._step, self.job, "加载本段对话")
        source = self.job.get("route_source")
        with obs.observe("routing", "reuse" if self.job.get("decision_json") else source or "direct"):
            if source:
                await asyncio.to_thread(self.service._step, self.job, "核对当前任务与交付要求")
                self.decision = await route(self.service, self.job)
                obs.mark(action=self.decision.action)
        return "plan"

    async def plan(self, state):
        job = self.job
        action = self.decision.action if self.decision else None
        target = "context"
        if action in ("status","clarify"):
            path, target = "report", "report"
        elif job["mode"] == "agent" and action != "follow_up":
            self.agent = ResearchAgent(self.service, job)
            clear = working_memory.goals(job["question"]).get("clear")
            path = "report" if clear else plans.presentation_path(self.agent.presentations)
            if clear:
                target = "clear"
        else:
            path = "qa"
        await asyncio.to_thread(plans.start, self.service.store, job, path, self.decision)
        if self.agent and job.get("lease") and job["lease"].epoch > 1:
            await asyncio.to_thread(self.service.files.discard_pending, job)
            checkpoint = json.loads(job["checkpoint_json"] or "{}")
            if checkpoint.get("delivery"):
                self.delivery = checkpoint["delivery"]
                return "recover"
            if checkpoint.get("research"):
                from app.tasks.research_checkpoint import restore
                with obs.observe("recovery", "research", version=job["plan_version"]):
                    await restore(self.agent, checkpoint)
                    obs.mark(restored=job["resume_index"])
                return "context"
            if any(key != "graph_cursor" and not key.startswith("route-") for key in checkpoint):
                raise ProviderError("interrupted")
        return target

    async def report(self, state):
        self.result = (self.decision.clarification or self.decision.goal, [])
        return "deliver"

    async def clear(self, state):
        await asyncio.to_thread(working_memory.clear, self.service.store, self.job)
        self.result = ("已清空当前对话和论文范围内的演示要求。原有稿件和历史消息仍保留。", [])
        return "deliver"

    async def recover(self, state):
        kind = "report" if self.delivery.get("report") else "html" if self.delivery.get("html") else "draft"
        with obs.observe("recovery", kind, version=self.job["plan_version"]):
            self.result = await self.agent.recover(self.delivery)
        return "deliver"

    async def context(self, state):
        if self.agent:
            work = self.agent.presentations
            if work.clarification or (work.spec and work.spec.action == "render_existing"):
                return "research"
        self.history = await self.service.context(self.job)
        return "research" if self.agent else "retrieve"

    async def retrieve(self, state):
        self.hits, self.coverage = await self.service.retrieve_qa(self.job, self.history)
        return "compose" if self.hits else "missing"

    async def missing(self, state):
        await asyncio.to_thread(plans.advance, self.service.store, self.job, "evidence", None,
                                "两次检索均未找到可用证据", blocked=True)
        self.result = ("本轮没有检索到论文证据。请补充论文中的术语、方法名或章节名称后再试。", [])
        return "deliver"

    async def compose(self, state):
        self.result = await self.service.compose_qa(self.job, self.history, self.hits, self.coverage)
        return "deliver"

    async def research(self, state):
        self.result = await self.agent.answer(self.history)
        return "deliver"

    async def deliver(self, state):
        if not self.result or not self.result[0].strip():
            raise ProviderError("agent_incomplete")
        return "end"


RUN_GRAPH = compile_flow(RunFlow, {
    "route": ("plan",),
    "plan": ("report","clear","recover","context"),
    "report": ("deliver",), "clear": ("deliver",), "recover": ("deliver",),
    "context": ("retrieve","research"),
    "retrieve": ("compose","missing"),
    "compose": ("deliver",), "missing": ("deliver",), "research": ("deliver",),
    "deliver": ("end",),
})


async def execute(service, job):
    flow = RunFlow(service, job)
    if not job.get("lease"):
        return await invoke_graph(RUN_GRAPH, flow, "route", 12)
    from app.tasks.graph_store import run_saver
    async with run_saver(service, job) as saver:
        return await invoke_graph(RUN_GRAPH, flow, "route", 12, saver=saver)
