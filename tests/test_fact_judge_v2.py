"""第二版核验只跑本地答卷。核对分句、标签边界、分组计数和出站请求上限。"""

import json

import pytest

from app.presentation import fact_judge_v2 as v2
from tests import phase4_fact_judge as trial
from tests.phase4_tasks import Probe, LIMIT


def record(label, refs=()):
    return dict(verdict=label, basis=list(refs), reason="本地示例")


def test_units_are_complete_and_blind():
    cases, key = trial.load_cases(v2=True)
    assert trial.fingerprint(cases) == trial.APPROVED_V2
    old, _ = trial.load_cases()
    assert old == {g:cases[g] for g in old}
    for g, packet in cases.items():
        messages = v2.messages(packet)
        data = json.loads(messages[1]["content"])
        assert len(messages) == 2 and set(data) == {"items","evidence"}
        assert data["evidence"] == packet["evidence"]
        for item in data["items"].values():
            assert set(item) <= {"refs","text","field","context","whole"}
        for unit in packet["items"]:
            parts = list(v2.split_text(unit["text"]))
            assert "".join(parts) == unit["text"]
            assert parts == [c["span"] for c in key[g][unit["id"]]]


@pytest.mark.parametrize("text", [
    "A、B、C 三种方法的准确率如何？", "准确率、召回率和耗时。", "不要写「只有一个地点、只测一次」。",
    "指标（仅记录训练集、没有验证集）需要核对。", "当前材料未说明是否反复评估。",
])
def test_preserve_lists_and_quoted_candidates(text):
    assert list(v2.split_text(text)) == [text]


def test_nonempty_unknown_cue_required_and_bad_key_is_local():
    packet = trial.load_cases()[0]["G0"]
    items = json.loads(v2.messages(packet)[1]["content"])["items"]
    assert items["C1"]["whole"] == items["C2"]["whole"] == packet["items"][0]["text"]
    raw = {"C1":record("supported", ["E1.L8"]), "C2":record("bounded"), "C3":record("bounded"),
           "C5":record("non_fact"), "C6":record("bounded"), "C7":record("contradicted", ["E1.L99"])}
    result = v2.validate_reply(packet, json.dumps(raw))
    assert "error" not in result["U1"]["claims"][0]
    assert result["U1"]["claims"][1]["error"] == result["U2"]["claims"][0]["error"] == "missing_uncertainty"
    assert result["U3"]["claims"][0]["error"] == "missing"
    assert "error" not in result["U5"]["claims"][0]
    assert result["U6"]["claims"][0]["error"] == "source"
    assert result["U5"]["claims"][0]["span"] == packet["items"][4]["text"]


@pytest.mark.parametrize("raw", ['{"C1":{},"C1":{}}','{"C100":{}}','{"C1":', '[]', 'null'])
def test_damaged_group_stays_unverified(raw):
    packet = trial.load_cases()[0]["G0"]
    assert all(r.get("error") == "invalid_response" for r in v2.validate_reply(packet, raw).values())


def test_missing_second_fragment_never_disappears():
    cases, key = trial.load_cases(v2=True)
    raw = json.dumps({"C1":record("supported",["E1.L1"])})
    reviews = {"N1":v2.validate_reply(cases["N1"],raw)}
    sets = trial.by_set(key,reviews)
    assert sets["same"]["checked"]["pending"] == [24,24]
    assert sets["new"]["checked"]["pending"] == [11,12]
    assert sets["new"]["rows"][1]["errors"] == ["missing"]


def test_guard_separates_model_errors_from_program_decisions():
    cases, key = trial.load_cases(v2=True)
    raw = {"C1":record("bounded"),"C2":record("bounded"),"C3":record("bounded")}
    group = v2.validate_reply(cases["G0"], json.dumps(raw))
    result = trial.by_set(key,{"G0":group})["same"]
    assert result["model"]["false_accept"] == [2,12]
    assert result["checked"]["false_accept"] == [0,12]
    assert result["checked"]["pending"] == [24,24]


def test_budget_replay_and_no_version_mix(tmp_path):
    cases, key = trial.load_cases(v2=True)
    sent = []
    def mock(host, port, path, token, payload):
        assert not payload.get("tools")
        assert payload["messages"] == v2.messages(list(cases.values())[len(sent)])
        data = json.loads(payload["messages"][1]["content"])
        sent.append(len(data["items"]))
        raw = json.dumps({cid:record("insufficient") for cid in data["items"]})
        body = dict(choices=[dict(finish_reason="stop",message=dict(content=raw))],
                    usage=dict(prompt_tokens=120,completion_tokens=20))
        return 200,json.dumps(body).encode()

    folder = tmp_path/"compare"
    def run(path=folder, cost=0):
        return trial.run_batch(cases,key,path,Probe("test-local-only",mock,prior_cost=cost),v2=True)
    result = run()
    assert sent == [7,3,3,3,4,4,6,6] and result["status"] == "finished"
    assert trial.replay(cases,key,folder,v2=True) == result["scores"]
    assert result["scores"]["same"]["checked"]["false_reject"] == [12,12]
    assert result["scores"]["new"]["checked"]["false_reject"] == [6,6]
    with pytest.raises(FileExistsError):
        run()
    assert run(tmp_path/"over",LIMIT)["status"] == "budget"
    cases["N1"]["items"][0]["text"] = "未经批准的材料"
    with pytest.raises(ValueError):
        run(tmp_path/"altered")
    assert len(sent)==8
