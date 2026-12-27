"""模拟队列接单与用户追问。未完成的汇报先有目标，随后才能跨 Run 接续。"""

import pytest
from fastapi import HTTPException

from app.chat.chat_schema import Question
from app.chat.chat_store import ChatStore
from tests.test_task_foundation import store, take, OWNER


def ask(store, key, question, *, batch="batch", mode="agent", retry=None):
    data = Question(question=question, request_id=key, model_config_id="c",
                    model_config_revision=1, context_epoch=1, mode=mode)
    return store.accept(OWNER, "s", data, retry, question, mode, "p", batch)


def pause(store, key="initial"):
    rid, _ = ask(store, key, "帮我做一次组会汇报")
    lease = take(store, rid, "agent")
    assert store.finish(rid, code="agent_limit", error="用量上限", lease=lease)
    return rid


def test_side_question_does_not_steal_paused_task(store):
    rid = pause(store)
    first = store.get(OWNER, "s").get("focus_task")
    assert first and first["status"] == "paused"
    aside, _ = ask(store, "aside", "Encoder 是什么？", mode="qa")
    store.finish(aside, answer="解释", lease=take(store, aside))
    reopened = ChatStore(store.db, store.clock, managed_modes={"qa","agent"})
    assert reopened.get(OWNER, "s")["focus_task"] == first
    resume, fresh = ask(reopened, "again", "继续")
    assert fresh and resume != rid
    assert ask(reopened, "again", "继续") == (resume, False)
    row = reopened.detail(OWNER, resume)
    assert row["continued_from_run_id"] == rid and row["question"] == "继续"
    assert row["conversation_task_id"] == first["task_id"] != store.detail(OWNER, aside)["conversation_task_id"]
    assert row["route_action"] == "resume"
    lease = take(reopened, resume, "agent")
    assert reopened.claimed_job(lease)["question"] == "帮我做一次组会汇报"
    reopened.finish(resume, code="agent_limit", error="上限", lease=lease)
    again, _ = ask(reopened, "third", "请继续。")
    assert reopened.detail(OWNER, again)["continued_from_run_id"] == resume
    assert reopened.claimed_job(take(reopened, again, "agent"))["question"] == "帮我做一次组会汇报"


def test_continue_cannot_copy_goal_across_batches(store):
    pause(store)
    with pytest.raises(HTTPException) as exc:
        ask(store, "again", "继续", batch="other")
    assert exc.value.status_code == 409
    assert len(store.runs(OWNER, "s", 20, 0)["runs"]) == 1


def test_named_followup_and_negation_never_resume(store):
    pause(store)
    for i, text in enumerate(("继续讲 Encoder", "先别继续，告诉我做到哪儿了")):
        rid, _ = ask(store, str(i), text)
        lease = take(store, rid, "agent")
        assert store.claimed_job(lease)["question"] == text
        assert store.detail(OWNER, rid).get("route_action") != "resume"
        store.finish(rid, answer="已说明", lease=lease)
    assert store.get(OWNER, "s").get("focus_task", {}).get("status") == "paused"


def test_no_silent_fallback_or_replay_after_unknown_charge(store):
    with pytest.raises(HTTPException) as exc:
        ask(store, "empty", "继续")
    assert exc.value.status_code == 409
    from app.tasks.calls import begin_call
    rid, _ = ask(store, "initial", "做一份组会汇报")
    lease = take(store, rid, "agent")
    begin_call(store.queue, lease, "agent-1")
    store.finish(rid, code="timeout", error="超时", lease=lease)
    assert store.detail(OWNER, rid)["status"] == "needs_confirmation"
    store.resolve(OWNER, rid)
    with pytest.raises(HTTPException) as exc:
        ask(store, "unsafe", "继续")
    assert exc.value.status_code == 409


def test_retry_keeps_original_goal_and_task(store):
    first = pause(store)
    rid, _ = ask(store, "second", "继续")
    store.finish(rid, code="agent_limit", error="用量上限", lease=take(store, rid, "agent"))
    again, _ = ask(store, "retry", "继续", retry=rid)
    assert store.claimed_job(take(store, again, "agent"))["question"] == "帮我做一次组会汇报"
    assert store.detail(OWNER, again)["conversation_task_id"] == store.detail(OWNER, first)["conversation_task_id"]


def test_retry_does_not_bypass_resume_scope_check(store):
    pause(store)
    rid, _ = ask(store, "second", "继续")
    store.finish(rid, code="agent_limit", error="上限", lease=take(store, rid, "agent"))
    with pytest.raises(HTTPException) as exc:
        ask(store, "retry", "继续", retry=rid, batch="other")
    assert exc.value.status_code == 409
