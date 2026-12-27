"""独立研究助手测试进程，模型使用替身，可在稿件、HTML 或报告提交后模拟退出。"""

import asyncio
import json
import os
import sys
from pathlib import Path

from app.observability import MemoryCollector
from app.llm import provider
from app.main import create_app
from app.presentation import presentation_service
from app.tasks.worker import serve
from tests.agent_fixtures import DemoModel
from tests.test_agent import simulated_inspection


def main(root):
    model = DemoModel(outline=(root/"outline_only").exists())

    def simulate(url, key, payload):
        with (root/"calls").open("a", encoding="utf-8") as log:
            log.write("called\n")
        if (root/"lose_call").exists():
            os._exit(22)
        if (root/"reject_route_setup").exists():
            raise provider.ProviderError("request_rejected")
        if payload.get("response_format") and "AgentDecision" in payload["messages"][0]["content"]:
            from tests.test_semantic_routing import proposed
            with (root/"routes").open("a") as stream:
                stream.write("route\n")
            decision = proposed()
            if (root/"structured").exists():
                decision.update(action="start",target_task_id=None,goal="查看结构并查证方法，制作组会大纲")
                decision["stages"][0]["depends_on"] = ["intro"]
                decision["stages"].insert(0,dict(id="intro",name="浏览",goal="查看章节",
                    depends_on=[],required_capabilities=["paper_inspection"],accept="取得论文结构"))
                if (root/"multiple").exists():
                    decision["stages"].insert(2,dict(id="results",name="结果",goal="查找实验结果",
                        depends_on=["S1"],required_capabilities=["evidence_retrieval"],accept="原文"))
                    decision["stages"][-1]["depends_on"] = ["results"]
            return {"content":json.dumps(decision)}
        if (root/"structured").exists() and payload.get("tools"):
            names = {t["function"]["name"] for t in payload["tools"]}
            if len(names) < 5:
                with (root/"main_steps").open("a") as log:
                    log.write(",".join(sorted(names))+"\n")
            if names == {"plan_presentation"}:
                assert "cedar" in payload["messages"][-2]["content"]
                if (root/"multiple").exists():
                    assert "evidence_2" in payload["messages"][-2]["content"]
        if not payload.get("tools") and not payload.get("response_format"):
            return {"content": "旧模型生成的交接摘要"}
        return model(url, key, payload)

    def inspect(raw):
        if (root/"lose_html").exists():
            os._exit(23)
        with (root/"checks").open("a") as log:
            log.write("check\n")
        return simulated_inspection(raw)

    provider.post_message = simulate
    presentation_service._inspect = inspect
    if (root/"lose_render").exists():
        def before_render(self, ident):
            os._exit(27)
        presentation_service.Presentations.render = before_render
    collector = None
    namespace = os.getenv("PAPERLENS_TEST_TRACE_NAMESPACE")
    if namespace:
        class Capture(MemoryCollector):
            """仅为跨进程断点测试转存白名单节点，文件位于 pytest 临时目录。"""

            def _append(self, row):
                saved = super()._append(row)
                if saved:
                    with (root/"observations.jsonl").open("a", encoding="utf-8") as out:
                        out.write(json.dumps(row) + "\n")
                return saved

        collector = Capture(namespace=bytes.fromhex(namespace))
    api = create_app(root/"agent.sqlite3", qa_queue=True, observations=collector)
    original = api.state.chat.files.register

    def register(job, entries, **kwargs):
        saved = original(job, entries, **kwargs)
        if (root/"lose_draft").exists() and saved[-1]["kind"] == "outline":
            os._exit(26)
        if (root/"lose_report").exists() and saved[-1]["kind"] == "report":
            os._exit(24)
        return saved

    api.state.chat.files.register = register
    if (root/"lose_evidence").exists():
        from app.tasks import plans
        advance = plans.advance
        def stop_after_evidence(store, job, sid, *args, **kwargs):
            advance(store, job, sid, *args, **kwargs)
            if sid == ("inspect" if (root/"inspect_only").exists() else "evidence"):
                os._exit(28)
        plans.advance = stop_after_evidence
    if (root/"lose_decision").exists():
        from app.routing import worker as router
        commit = router.commit
        def stop_after_commit(*args):
            commit(*args)
            os._exit(25)
        router.commit = stop_after_commit
    from app.db.graph_checkpoints import run_async
    run_async(serve(api.state.chat))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
