"""6E/6F 隔离验证。执行真实 LangGraph 和 SQLite 检查点，用固定响应代替论文、模型和文件服务。

直接运行此脚本即可。仅写入临时目录，不导入工作台，不需要 Docker 或用户凭证。
"""

from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from typing import TypedDict
import unittest

from langgraph.graph import END, START, StateGraph


class RunState(TypedDict, total=False):
    """检查点只记录执行位置、计数和引用。真实接入时由业务库重新核对权限。"""

    task: str
    plan: list[str]
    done: list[str]
    replans: int
    evidence: str
    result: str
    status: str


class SimulatedFailure(Exception):
    """在指定边界模拟 Worker 异常退出，随后关闭连接并重新编译图。"""


def continuation(db, owner, session, question, *, epoch, batch):
    """仅验证明确的“继续”与单一焦点。批次、账号或模型阶段不同，不自动带回证据。"""
    if question.strip() != "继续":
        return None
    row = db.execute("""SELECT task, evidence FROM focus
        WHERE owner=? AND session=? AND epoch=? AND batch=? AND status='paused'""",
        (owner, session, epoch, batch)).fetchone()
    if not row:
        return None
    return {"task": row[0], "evidence": row[1]}


def build_graph(saver, db, run_id, fault):
    """固定计划代替主 Agent，检验阶段调度、验证、重规划和恢复边界。"""
    def record(action):
        with db:
            db.execute("INSERT INTO actions VALUES (?, ?)", (run_id, action))

    async def plan(state):
        # 两种任务都有计划。模拟一次新 Run 使用已通过范围校验的前序证据引用。
        stages = ["search", "answer" if state["task"] == "qa" else "outline"]
        done = ["search"] if state.get("evidence") else []
        return {"plan": stages, "done": done, "replans": 0, "status": "running"}

    async def execute(state):
        step = state["plan"][len(state["done"])]
        if step.startswith("search"):
            record("search")
            return {"evidence": "" if fault == "no_evidence" else f"ref-{run_id}"}
        if fault == "budget_exhausted":
            return {"status": "paused"}
        if fault == "before_send":
            raise SimulatedFailure("before_send")

        # 故障窗口位于业务提交和图检查点之间。模拟台账独立于检查点，跨重建保留。
        row = db.execute("SELECT result FROM calls WHERE run_id=? AND step=?", (run_id, step)).fetchone()
        if row:
            if not row[0]:
                return {"status": "needs_confirmation"}
            return {"result": row[0]}
        with db:
            db.execute("INSERT INTO calls VALUES (?, ?, NULL)", (run_id, step))
        record("mock_send")
        if fault == "unknown_result":
            raise SimulatedFailure("unknown_result")
        result = f"{step}-1"
        with db:
            db.execute("UPDATE calls SET result=? WHERE run_id=? AND step=?", (result, run_id, step))
        if fault == "after_save":
            raise SimulatedFailure("after_save")
        return {"result": result}

    async def verify(state):
        step = state["plan"][len(state["done"])]
        if state["status"] == "needs_confirmation":
            return {"status": "needs_confirmation"}
        if step.startswith("search") and not state.get("evidence"):
            return {"status": "replan" if state["replans"] < 3 else "paused"}
        if not step.startswith("search") and not state.get("result"):
            return {"status": "paused"}
        done = [*state["done"], step]
        return {"done": done, "status": "completed" if done == state["plan"] else "running"}

    async def replan(state):
        # 测试替身只替换未完成的检索阶段。初始计划计为 V1，最多到 V4。
        number = state["replans"] + 1
        steps = list(state["plan"])
        steps[len(state["done"])] = f"search_variant_{number}"
        record("replan")
        return {"replans": number, "plan": steps, "status": "running"}

    graph = StateGraph(RunState)
    for node in (plan, execute, verify, replan):
        graph.add_node(node)
    graph.add_edge(START, "plan")
    graph.add_edge("plan", "execute")
    graph.add_edge("execute", "verify")
    graph.add_conditional_edges("verify", lambda state: state["status"], {
        "running": "execute", "replan": "replan", "completed": END,
        "paused": END, "needs_confirmation": END,
    })
    graph.add_edge("replan", "execute")
    return graph.compile(checkpointer=saver)


class GraphRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.graph_db = str(Path(tmp.name) / "graph.sqlite3")
        self.business_db = Path(tmp.name) / "mock.sqlite3"
        with closing(sqlite3.connect(self.business_db)) as db:
            db.executescript("""
                CREATE TABLE actions(run_id TEXT, action TEXT);
                CREATE TABLE calls(run_id TEXT, step TEXT, result TEXT, PRIMARY KEY(run_id,step));
                CREATE TABLE focus(owner TEXT, session TEXT, epoch INTEGER, batch TEXT, task TEXT,
                    status TEXT, evidence TEXT, PRIMARY KEY(owner,session));
            """)

    def count(self, action):
        with closing(sqlite3.connect(self.business_db)) as db:
            return db.execute("SELECT count(*) FROM actions WHERE action=?", (action,)).fetchone()[0]

    def checkpointer(self):
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        return AsyncSqliteSaver.from_conn_string(self.graph_db)

    def thread_id(self, rid):
        return rid

    async def invoke(self, rid, inputs, fault=None):
        # 每次调用重新打开连接并创建一个图，防止依赖 Python 对象的内存状态。
        config = {"configurable": {"thread_id": self.thread_id(rid)}, "recursion_limit": 32}
        with closing(sqlite3.connect(self.business_db)) as db:
            async with self.checkpointer() as saver:
                graph = build_graph(saver, db, rid, fault)
                if inputs is None:
                    checkpoint = await graph.aget_state(config)
                    self.assertEqual(checkpoint.next, ("execute",))
                    self.assertEqual(checkpoint.values["done"], ["search"])
                return await graph.ainvoke(inputs, config, durability="sync")

    async def test_simple_question_has_plan(self):
        state = await self.invoke("r1", {"task": "qa"})
        self.assertEqual(state["plan"], ["search", "answer"])
        self.assertEqual(state["done"], state["plan"])
        self.assertEqual(self.count("mock_send"), 1)

    async def test_new_run_isolated_from_previous_topic(self):
        await self.invoke("r1", {"task": "qa"})
        state = await self.invoke("r2", {"task": "presentation"})
        self.assertEqual(state["result"], "outline-1")
        self.assertEqual(self.count("search"), 2)

    async def paused_presentation(self):
        # 第一轮已回答 Encoder，第二轮汇报完成检索就用完预算。模拟后端提交焦点记录。
        await self.invoke("r1", {"task": "qa"})
        previous = await self.invoke("r2", {"task": "presentation"}, "budget_exhausted")
        self.assertEqual((previous["done"], previous["status"]), (["search"], "paused"))
        with closing(sqlite3.connect(self.business_db)) as db, db:
            db.execute("INSERT INTO focus VALUES ('u1','s1',1,'b1',?,?,?)",
                       (previous["task"], previous["status"], previous["evidence"]))

    async def test_continue_paused_presentation_in_new_run(self):
        await self.paused_presentation()
        with closing(sqlite3.connect(self.business_db)) as db:
            inputs = continuation(db, "u1", "s1", "继续", epoch=1, batch="b1")
        self.assertEqual(inputs, {"task": "presentation", "evidence": "ref-r2"})
        state = await self.invoke("r3", inputs)
        self.assertEqual(state["done"], ["search", "outline"])
        self.assertEqual(state["evidence"], "ref-r2")
        self.assertEqual(state["result"], "outline-1")
        self.assertEqual(self.count("search"), 2)

    async def test_continue_never_reuses_invalid_scope(self):
        await self.paused_presentation()
        with closing(sqlite3.connect(self.business_db)) as db:
            for user, sid, epoch, batch in [("u2","s1",1,"b1"), ("u1","s2",1,"b1"),
                                             ("u1","s1",2,"b1"), ("u1","s1",1,"b2")]:
                self.assertIsNone(continuation(db, user, sid, "继续", epoch=epoch, batch=batch))
            self.assertIsNone(continuation(db, "u1", "s1", "继续讲 Encoder", epoch=1, batch="b1"))

    async def test_three_replans_then_pause(self):
        state = await self.invoke("r1", {"task": "presentation"}, "no_evidence")
        self.assertEqual((state["status"], state["replans"]), ("paused", 3))
        self.assertEqual(self.count("search"), 4)
        self.assertEqual(self.count("replan"), 3)
        self.assertEqual(self.count("mock_send"), 0)

    async def recover(self, fault):
        with self.assertRaisesRegex(SimulatedFailure, fault):
            await self.invoke("r1", {"task": "presentation"}, fault)
        state = await self.invoke("r1", None)
        self.assertEqual(self.count("search"), 1)
        self.assertEqual(self.count("mock_send"), 1)
        return state

    async def test_resume_before_send(self):
        state = await self.recover("before_send")
        self.assertEqual(state["status"], "completed")

    async def test_unknown_result_is_not_resent(self):
        state = await self.recover("unknown_result")
        self.assertEqual(state["status"], "needs_confirmation")
        self.assertNotIn("result", state)

    async def test_reuse_saved_result_after_failure(self):
        state = await self.recover("after_save")
        self.assertEqual(state["result"], "outline-1")
        self.assertEqual(state["status"], "completed")


if __name__ == "__main__":
    unittest.main(verbosity=2)
