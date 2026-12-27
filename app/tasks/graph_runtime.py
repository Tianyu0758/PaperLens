"""编译串行状态图。图通道只传控制字段，业务对象和敏感材料留在本轮 Runtime。"""
from typing import TypedDict

from langgraph.graph import START, END, StateGraph
from langgraph.runtime import Runtime
from langsmith import tracing_context


class Control(TypedDict, total=False):
    epoch: int
    next: str
    version: int
    stage: str
    turn: int
    models: int
    tools: int


def _node(name):
    async def invoke(state: Control, runtime: Runtime):
        flow = runtime.context
        target = await getattr(flow, name)(state)
        return {"next":target, **flow.progress()}
    return invoke


def compile_flow(flow_type, edges):
    """邻接表限定每个节点可选的出口，不允许模型直接指定路由或重试策略。"""
    graph = StateGraph(Control, context_schema=flow_type)
    graph.add_edge(START, next(iter(edges)))
    for name, targets in edges.items():
        graph.add_node(name, _node(name))
        graph.add_conditional_edges(name, lambda state: state["next"],
                                    {key: END if key=="end" else key for key in targets})
    return graph.compile(name=flow_type.__name__)


async def invoke_graph(graph, flow, first, limit, *, saver=None):
    config = {"recursion_limit":limit, "callbacks":[]}
    initial = {"next":first}
    if saver is not None:
        graph = graph.copy(update={"checkpointer":saver})
        config["configurable"] = {"thread_id":flow.job["run_id"]}
        initial["epoch"] = flow.job["lease"].epoch
    # 沿用 PaperLens 的本地观测，禁止由环境变量额外开启 LangSmith 上报。
    with tracing_context(enabled=False):
        await graph.ainvoke(initial, context=flow, config=config, durability="sync" if saver else None)
    return flow.result
