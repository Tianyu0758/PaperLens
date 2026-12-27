"""对话的付费边界。发出前持久化意图，中间结果随步骤提交，最终答案随任务提交。"""

import hashlib
import json

from app.llm.provider import ProviderError
from .calls import begin_call, settle_call

# 无法证明请求未到达或未执行时保留意图，由收尾事务改为待确认。
REJECTED = frozenset({"unauthorized", "insufficient_balance", "insufficient_quota",
                      "key_unavailable", "blocked_address", "request_rejected", "not_found", "rate_limited", "redirect"})


def _continues_delivery(call, delivery):
    try:
        fn = call["function"]
        if "html" not in delivery:
            return (delivery.get("target") == "html" and fn["name"] == "render_presentation"
                    and json.loads(fn["arguments"]) == {"plan_artifact_id":delivery["plan"]})
        return (fn["name"] == "preview_presentation"
                and json.loads(fn["arguments"]) == {"html_artifact_id":delivery["html"]})
    except (KeyError, TypeError, ValueError):
        return False


def _diagnose(store, lease, call_id, purpose, reason):
    """只写白名单标签。保留 intent，交给原有计费保护处理。"""
    if purpose not in ("planner_loop","plan_json","plan_repair","main_loop","routing",
                       "qa_keywords","qa_answer","history_summary"):
        purpose = "model"
    if reason not in ("connect_timeout","connect_network","send_timeout","send_network",
                      "response_timeout","response_network","response_size","output_limit",
                      "response_format","invalid_response","provider_error","network_error",
                      "timeout","commit_error"):
        reason = "internal_error"
    try:
        with store.db.connection(write=True) as db:
            store.queue.check(db, lease, store.now())
            db.execute("""UPDATE model_calls SET error_code=? WHERE call_id=? AND dispatch_id=?
                          AND state='intent'""", (purpose+"."+reason, call_id, lease.dispatch_id))
    except Exception:
        # 账库故障或租约已经失效时，诊断失败不能覆盖原异常。
        return


def paid_request(store, job, step, send, *, purpose=None):
    lease = job["lease"]
    call_id = begin_call(store.queue, lease, step)
    try:
        result = send()
    except ProviderError as exc:
        if str(exc) in REJECTED:
            with store.db.connection(write=True) as db:
                settle_call(db, lease, store.now(), call_id, error_code=str(exc))
        else:
            _diagnose(store, lease, call_id, purpose, exc.diagnostic or str(exc))
        raise
    except Exception:
        _diagnose(store, lease, call_id, purpose, "internal_error")
        raise
    try:
        return _commit_result(store, job, step, lease, call_id, result)
    except Exception:
        _diagnose(store, lease, call_id, purpose, "commit_error")
        raise


def _commit_result(store, job, step, lease, call_id, result):
    if step == "answer":
        job["answer_call"] = call_id
    else:
        with store.db.connection(write=True) as db:
            now = store.now()
            task = store.queue.check(db, lease, now)
            checkpoint = json.loads(task["checkpoint_json"] or "{}")
            checkpoint.pop("research", None)
            if step.startswith("agent-"):
                # 研究助手的原始回包可能含脚本或工具参数。只存完成凭据，不按摘要重放模型。
                raw = json.dumps(result, ensure_ascii=False, sort_keys=True).encode()
                checkpoint[step] = {"sha256": hashlib.sha256(raw).hexdigest()}
                if isinstance(result, list):
                    # 只允许继续同一稿件的渲染或检查。
                    delivery = checkpoint.get("delivery")
                    if delivery and not all(_continues_delivery(c, delivery) for c in result):
                        checkpoint.pop("delivery", None)
            else:
                checkpoint[step] = result
            db.execute("UPDATE runs SET checkpoint_json=? WHERE run_id=?",
                       (json.dumps(checkpoint, ensure_ascii=False), lease.task_id))
            settle_call(db, lease, now, call_id, result_ref="checkpoint:"+step)
    return result
