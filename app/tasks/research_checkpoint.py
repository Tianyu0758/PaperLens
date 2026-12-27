"""只保存已验收的阶段定位，接管时通过原论文读取接口重建交接材料。"""
import asyncio
import json

from app.agents.stage_context import LIMIT_GAP, excerpts, optional_gap
from app.llm.provider import ProviderError


def snapshot(agent):
    job = agent.job
    if not job.get("lease"):
        return None
    hits = {}
    for sid, group in job.get("stage_evidence", {}).items():
        hits[sid] = []
        for row in group["hits"]:
            item = agent.evidence[row["evidence_id"]]
            hits[sid].append(dict(paper=item.paper_id, batch=item.ingestion_id, chunk=item.chunk_id,
                                  section=item.section_id, offset=item.offset, length=len(item.text),
                                  source=item.source_id, eid=item.evidence_id))
    return dict(version=job["plan_version"], structure=job.get("stage_structure"),
                hits=hits, models=agent.model_count, tools=agent.tool_count,
                turn=job["main_turn"], compared=agent.compared)


def settled(checkpoint, calls):
    """每个调用都必须已结算且属于本次阶段交接前的完整序列。"""
    saved = checkpoint.get("research")
    if not isinstance(saved, dict) or not checkpoint.get("graph_cursor"):
        return False
    count = saved.get("models")
    if type(count) is not int or not 0 < count <= 48:
        return False
    routes = sum(key.startswith("route-") for key in checkpoint)
    keys = {f"route-{n}" for n in range(1, routes+1)}
    keys.update(f"agent-{n}" for n in range(routes+1, count+1))
    return (len(calls) == count and keys <= checkpoint.keys()
            and keys == {c["step_key"] for c in calls if c["state"] == "succeeded"})


def validate(agent, checkpoint):
    from app.tasks import plans
    job, store = agent.job, agent.service.store
    saved = checkpoint["research"]
    with store.db.connection() as db:
        rid = plans.checked(store, job, db)
        plan = plans.current(db, rid)
        stages = db.execute("""SELECT * FROM run_stages WHERE run_id=? AND version=?
                               ORDER BY position""", (rid, plan["version"])).fetchall()
        calls = db.execute("SELECT step_key,state FROM model_calls WHERE run_id=?", (rid,)).fetchall()
    if not settled(checkpoint, calls) or saved["version"] != plan["version"] or not job.get("stage_goals"):
        raise ValueError("计划或调用记录已变化")
    expected = job["stage_goals"]
    if plan["version"] == 2 and "inspect" not in expected:
        expected = {"inspect":plans.INSPECTION_GOAL, **expected}
    goals = {s["stage_id"]:s["goal"] for s in stages}
    if (list(goals.items()) != list(expected.items()) or plan["delivery"] != plans.presentation_path(agent.presentations)
            or saved["models"] != saved["turn"] + job["route_calls"]
            or not 0 < saved["tools"] <= saved["turn"] <= 28):
        raise ValueError("阶段或预算不一致")
    pending = next(i for i,s in enumerate(stages) if s["status"]=="running")
    if (not pending or not (stages[pending]["stage_id"].startswith("evidence") or stages[pending]["stage_id"]=="draft")
            or any(s["status"] != "pending" for s in stages[pending+1:])):
        raise ValueError("无可恢复的查证阶段")
    passed = stages[:pending]
    if set(saved["hits"]) != {s["stage_id"] for s in passed if s["stage_id"].startswith("evidence")
                              and s["status"]=="passed"}:
        raise ValueError("查证阶段不匹配")
    job["stage_goals"] = goals
    return passed


async def read_hit(agent, item):
    pid = item["paper"]
    if agent.sources.pairs.get(pid) != item["batch"] or not 1 <= item["length"] <= 20000:
        raise ValueError("证据来源失效")
    job = dict(agent.job, paper_id=pid, ingestion_id=item["batch"])
    selector = {"chunk_id" if item["chunk"] else "section_id":item["chunk"] or item["section"],
                "offset":item["offset"], "limit":item["length"]}
    rows = await asyncio.to_thread(agent.sources.begin, [pid])
    try:
        agent.titles[pid] = rows[pid].title
        data = await agent.service.rag.paper_text(job, selector)
    finally:
        await asyncio.to_thread(agent.sources.end, [pid])
    row = data["results"][0]
    if item["source"] is None:
        # 检索命中使用整块标识，精读命中另外包含字符区间。
        if item["offset"] or not item["chunk"] or data["total_chars"] != item["length"]:
            raise ValueError("切片范围改变")
        row.pop("source_id", None)
    hit = agent.capture(row, item["offset"])
    if hit["evidence_id"] != item["eid"] or hit["section_id"] != item["section"]:
        raise ValueError("证据内容已变化")
    return hit


async def restore(agent, checkpoint):
    job, saved = agent.job, checkpoint["research"]
    await agent.service.check_tool(job)
    try:
        stages = await asyncio.to_thread(validate, agent, checkpoint)
        compare = len(agent.aliases)>1 and agent.sources.snap.strategy=="compare"
        for stage in stages:
            sid = stage["stage_id"]
            if sid == "inspect" and stage["status"]=="passed" and stage["result_ref"]=="structure":
                job["stage_structure"] = saved["structure"]
            elif stage["status"]=="blocked" and stage["gap"]==LIMIT_GAP and optional_gap(job,stage["goal"]):
                job["stage_gaps"] = [LIMIT_GAP]
            elif sid.startswith("evidence") and stage["status"]=="passed":
                ids = json.loads(stage["result_ref"])
                items = saved["hits"][sid]
                if not items or any(i["chunk"] not in ids for i in items):
                    raise ValueError("切片定位不匹配")
                if compare and {i["paper"] for i in items} != set(agent.aliases):
                    raise ValueError("比较证据不完整")
                rows = [await read_hit(agent, item) for item in items]
                job.setdefault("stage_evidence", {})[sid] = dict(goal=stage["goal"], hits=excerpts(rows,compare))
            else:
                raise ValueError("缺少阶段结果")
        agent.model_count, agent.tool_count = saved["models"], saved["tools"]
        agent.compared = saved["compared"]
        job.update(resume_index=len(stages), resume_turn=saved["turn"])
    except (ValueError, TypeError, KeyError, IndexError, StopIteration):
        raise ProviderError("graph_conflict") from None
    await agent.stage("已核对上次查证进度，继续执行下一阶段")
