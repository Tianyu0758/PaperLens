"""为每个 Run 保存串行计划，只有当前执行者能追加版本和提交阶段结果。"""

import json

from app import observability as obs
from app.llm.provider import ProviderError
from app.tasks.lease import guard_run
from app.tasks.states import event

# 模型提议的阶段不能自行指定验收条件或授权新工具。
STAGES = {
    "inspect": ("查看论文结构", "structure_read"),
    "report": ("说明当前情况", "answer_saved"),
    "evidence": ("检索论文证据", "chunks_located"),
    "answer": ("根据证据作答并保存", "answer_saved"),
    "research": ("按需查阅资料并回答", "answer_saved"),
    "draft": ("核对资料并编写大纲和源稿", "draft_verified"),
    "source": ("核对指定源稿版本", "source_verified"),
    "render": ("生成关联源稿的 HTML", "html_linked"),
    "preview": ("核对 HTML 并保存检查报告", "report_linked"),
    "compute": ("执行计算并核对结果", "calculation_returned"),
}
PATHS = {
    "report": ("report",), "qa": ("evidence", "answer"), "research": ("research",),
    "outline": ("draft",), "inherit": ("draft",),
    "html": ("draft", "render", "preview"), "render": ("source", "render", "preview"),
}


def presentation_path(work):
    if work.clarification:
        return "report"
    if work.spec:
        return "render" if work.spec.action == "render_existing" else work.spec.delivery.kind
    if work.intent.mode == "render":
        return "render"
    if work.intent.mode in ("make", "edit"):
        return work.intent.delivery or ("inherit" if work.intent.mode == "edit" else "outline")
    return "research"


def current(db, rid):
    return db.execute("SELECT * FROM run_plans WHERE run_id=? ORDER BY version DESC LIMIT 1",
                      (rid,)).fetchone()


def summary(db, rid):
    plan = current(db, rid)
    if not plan:
        return None
    rows = db.execute("""SELECT stage_id AS id,goal,depends_on,status,gap FROM run_stages
                         WHERE run_id=? AND version=? ORDER BY position""", (rid, plan["version"]))
    return dict(version=plan["version"], delivery=plan["delivery"], source=plan["source"],
                reason=plan["reason"], stages=[dict(row) for row in rows])


def append(db, rid, now, goal, path, source, *, expected=0, reason=None, compute=False, goals=None):
    """写事务内比较当前版本，重复方案不消耗重规划次数。"""
    previous = summary(db, rid)
    version = previous["version"] if previous else 0
    if version != expected:
        raise ProviderError("route_changed")
    ids = tuple(goals) if goals else (("compute",) if compute else ()) + PATHS[path]
    delivery = {"qa":"answer", "report":"answer", "research":"answer", "render":"html"}.get(path, path)
    if previous:
        if previous["delivery"] == delivery and tuple(s["id"] for s in previous["stages"]) == ids:
            return version
        if version >= 4:
            raise ProviderError("replan_limit")
        if not reason:
            raise ValueError("重规划必须说明原因")
        db.execute("""UPDATE run_stages SET status='superseded'
                      WHERE run_id=? AND version=? AND status IN ('pending','running')""", (rid, version))
    version += 1
    db.execute("INSERT INTO run_plans VALUES(?,?,?,?,?,?,?)",
               (rid, version, goal, delivery, source, reason, now))
    for i, sid in enumerate(ids):
        label, check = STAGES["evidence" if sid.startswith("evidence_") else sid]
        db.execute("INSERT INTO run_stages VALUES(?,?,?,?,?,?,?,?,NULL,NULL)",
                   (rid, version, sid, i, goals[sid] if goals else label, ids[i-1] if i else None,
                    check, "pending" if i else "running"))
    # SSE 只通知版本和固定的调整原因，阶段目标通过有权限的 Run 详情读取。
    event(db, rid, "plan.updated", now, stage="已调整执行计划" if previous else "已制定执行计划",
          version=version, reason=reason)
    return version


def checked(store, job, db):
    rid = job["run_id"]
    guard_run(db, rid, store.now(), job.get("lease"))
    if not db.execute("SELECT 1 FROM runs WHERE run_id=? AND status='running'", (rid,)).fetchone():
        raise ProviderError("route_changed")
    return rid


def start(store, job, path, decision=None):
    if decision and decision.action in ("resume","start") and path in ("outline","html"):
        from app.routing.stage_policy import compile_stages
        job["stage_goals"] = compile_stages(decision)
    with store.db.connection(write=True) as db:
        rid = checked(store, job, db)
        plan = current(db, rid)
        with obs.observe("plan", "load" if plan else "create"):
            if plan:
                job["plan_version"] = plan["version"]
            else:
                job["plan_version"] = append(db, rid, store.now(), decision.goal if decision else job["question"],
                                             path, job.get("route_source") or "rule", goals=job.get("stage_goals"))
            record = summary(db, rid)
            obs.mark(version=record["version"], delivery=record["delivery"], stage_count=len(record["stages"]))


INSPECTION_GOAL = "浏览论文结构以定位待查章节"


def add_inspection(store, job):
    """仅在首次查证还没有通过时，允许为原计划前置一次结构核对。"""
    goals = job["stage_goals"]
    if next(iter(goals)) != "evidence":
        raise ProviderError("route_changed")
    revised = {"inspect":INSPECTION_GOAL, **goals}
    with store.db.connection(write=True) as db:
        rid = checked(store, job, db)
        plan = current(db, rid)
        state = summary(db, rid)["stages"][0]
        if state["id"] != "evidence" or state["status"] != "running":
            raise ProviderError("route_changed")
        with obs.observe("plan", "replan", trigger="inspection"):
            version = append(db, rid, store.now(), plan["goal"], plan["delivery"], "model",
                             expected=job["plan_version"], reason="直接查证未取得原文，先核对章节",
                             goals=revised)
            obs.mark(version=version, stage_count=len(revised), delivery=plan["delivery"])
    job.update(plan_version=version, stage_goals=revised)


def change(store, job, path, reason, compute=False):
    if "plan_version" not in job:
        return
    with store.db.connection(write=True) as db:
        rid = checked(store, job, db)
        previous = current(db, rid)
        if job.get("stage_goals") and previous["delivery"] == path and not compute:
            if previous["version"] != job["plan_version"]:
                raise ProviderError("route_changed")
            return
        before = job["plan_version"]
        job["plan_version"] = append(db, rid, store.now(), previous["goal"], path, "executor",
                                     expected=before, reason=reason, compute=compute)
        if job["plan_version"] != before:
            with obs.observe("plan", "replan", trigger="compute" if compute else "delivery"):
                record = summary(db, rid)
                obs.mark(version=record["version"], delivery=record["delivery"], stage_count=len(record["stages"]))


def advance(store, job, sid, ref, gap=None, *, blocked=False, allow_gap=False, research=None):
    """只按顺序推进。恢复过程中允许再次核对已登记的结果。"""
    if "plan_version" not in job:
        return
    with store.db.connection(write=True) as db:
        rid = checked(store, job, db)
        version = job["plan_version"]
        if current(db, rid)["version"] != version:
            raise ProviderError("route_changed")
        changed = db.execute("""UPDATE run_stages SET status=?,result_ref=?,gap=?
            WHERE run_id=? AND version=? AND stage_id=? AND status='running'""",
            ("blocked" if blocked else "passed", ref, gap, rid, version, sid)).rowcount
        if changed and (not blocked or allow_gap):
            db.execute("""UPDATE run_stages SET status='running'
                          WHERE run_id=? AND version=? AND depends_on=? AND status='pending'""",
                       (rid, version, sid))
            if research is not None:
                task = store.queue.check(db, job["lease"], store.now())
                checkpoint = json.loads(task["checkpoint_json"] or "{}")
                checkpoint["research"] = research
                db.execute("UPDATE runs SET checkpoint_json=? WHERE run_id=?", (json.dumps(checkpoint),rid))
        if changed:
            event(db, rid, "plan.updated", store.now(), stage="已更新阶段进度", version=version)


def finish(db, rid, status):
    """与回答保存或队列终止同事务提交，失败时保留已完成的阶段。"""
    plan = current(db, rid)
    if not plan:
        return
    pair = (rid, plan["version"])
    if status == "completed":
        db.execute("""UPDATE run_stages SET status='passed',result_ref=?
                      WHERE run_id=? AND version=? AND status='running' AND check_name='answer_saved'""",
                   ("answer:"+rid, *pair))
    state = "failed" if status == "failed" else "blocked"
    db.execute("""UPDATE run_stages SET status=CASE WHEN status='running' THEN ? ELSE 'blocked' END,
                  gap=COALESCE(gap,?) WHERE run_id=? AND version=? AND status IN ('running','pending')""",
               (state, "未取得阶段结果" if status == "completed" else "执行未完成", *pair))
