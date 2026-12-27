"""模型计费保护。先独立提交意图，成功的结果引用必须和可核实的输出一起提交。"""

from uuid import uuid4

from app.accounts.auth import stamp
from .lease import LostLease, require
from .outbox import AGENT, RUNS


def begin_call(queue, lease, step_key):
    """step_key 由后端按逻辑步骤生成，不含提示词或密钥。重复意图不得再次发送。"""
    if lease.kind not in AGENT or not step_key or len(step_key)>128:
        raise ValueError("无效的模型调用步骤")
    with queue.db.connection(write=True) as db:
        now = stamp(queue.clock())
        task = queue.check(db, lease, now)
        is_run = lease.kind in RUNS
        field = "run_id" if is_run else "switch_id"
        revision = task["model_config_revision" if is_run else "source_revision"]
        if db.execute(f"""SELECT 1 FROM model_calls WHERE {field}=? AND
                      (step_key=? OR state IN ('intent','unknown'))""", (lease.task_id, step_key)).fetchone():
            raise ValueError("调用已登记或尚有未核实的请求，禁止自动重发")
        ident = str(uuid4())
        db.execute(f"""INSERT INTO model_calls(call_id,{field},step_key,attempt_no,
            dispatch_id,model_config_revision,state,started_at) VALUES(?,?,?,1,?,?,'intent',?)""",
            (ident,lease.task_id,step_key,lease.dispatch_id,revision,now))
        return ident


def settle_call(db, lease, now, call_id, *, result_ref=None, error_code=None, provider_request_id=None):
    """仅登记已核实的成功或明确失败，发送结果不明时保留意图供恢复流程核实。"""
    require(db, lease, now)
    if bool(result_ref) == bool(error_code):
        raise ValueError("需要唯一的结果引用或明确错误码")
    changed = db.execute("""UPDATE model_calls SET state=?,settled_at=?,result_ref=?,error_code=?,
            provider_request_id=? WHERE call_id=? AND dispatch_id=? AND state='intent'""",
            ("succeeded" if result_ref else "failed",now,result_ref,error_code,provider_request_id,
             call_id,lease.dispatch_id))
    if not changed.rowcount:
        raise LostLease()
