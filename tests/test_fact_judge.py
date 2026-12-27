"""核验回归只读固定材料，模拟模型返回和计费出口，不能向真实模型发送请求。"""

import json
from types import SimpleNamespace

import pytest

from app.agents.agent import MAIN, PLANNER
from app.presentation import fact_judge as judge
from app.presentation.fact_check import EVIDENCE_RULES, arithmetic_issue, review_packet
from app.presentation.presentation_schema import Presentation
from app.presentation.presentation_service import Presentations
from tests import phase4_fact_judge as trial
from tests.phase4_tasks import LIMIT, Probe


def deck_fixture():
    return Presentation.model_validate({
        "deck_id": "draft-001", "revision": 1, "paper_id": "private-paper", "title": "结果",
        "slides": [dict(slide_id="results", template="results", title="80% → 85%，提升 6 个百分点",
                        speaker_notes="这是建议。", evidence_ids=["main"],
                        chart=dict(categories=["原方法", "新方法"], series=[dict(name="准确率", values=[80, 85])],
                                   unit="%", evidence_ids=["chart"]))],
        "evidence": [dict(evidence_id=e, paper_id="private-paper", ingestion_id="batch-1",
                          section_path="结果", text=text) for e, text in
                     [("main", "Test on T1."), ("chart", "80%\n85%"), ("other", "未引材料")]]
    })


def test_sources_positions_and_prompt():
    deck = deck_fixture()
    assert EVIDENCE_RULES in MAIN and EVIDENCE_RULES in PLANNER
    pairs = {"private-paper": "batch-1"}
    agent = SimpleNamespace(files=None, job={"question":"请制作汇报"}, sources=SimpleNamespace(pairs=pairs),
                            evidence={e.evidence_id: e.model_copy() for e in deck.evidence})
    service = Presentations(agent)
    service.check_facts(deck)
    assert service.fact_warnings[("draft-001", 1)] == [("results", "title")]
    packet, locations = review_packet(deck, pairs)
    wire = judge.messages(packet)[1]["content"]
    assert not any(s in wire for s in ("private-paper", "batch-1", "未引材料", "draft-001"))
    assert ("results", "speaker_notes") in locations.values()
    charts = [u for u in packet["items"] if u["field"].startswith("chart.")]
    assert len(charts) == 2 and all(u["refs"] == ["E2"] for u in charts)
    assert "新方法" in charts[1]["text"] and "85" in charts[1]["text"]
    with pytest.raises(ValueError, match="批次"):
        review_packet(deck, {"private-paper": "other"})
    deck.evidence[0].text = "替换过的正文"
    with pytest.raises(ValueError, match="原文"):
        service.check_facts(deck)


@pytest.mark.parametrize(("text", "issue"), [
    ("80% → 85%，提升 5 个百分点", False),
    ("80% → 85%，下降 5 个百分点", True),
    ("从85%降至80%，下降5个百分点", False),
    ("从72%到78%，相对提升了6%", True),
    ("从72%到78%，相对提升了8.33%", False),
    ("从0%到78%，相对提升了78%", True),
    ("只有一个测试集、只跑一次", False),
])
def test_arithmetic(text, issue):
    assert arithmetic_issue(text) is issue


def g0():
    cases, key = trial.load_cases()
    return cases["G0"], {"items":[dict(id=i, claims=c) for i, c in key["G0"].items()]}


def test_reference_coverage_and_bad_response():
    packet, reply = g0()
    result = judge.review(packet, lambda _:json.dumps(reply))
    assert len(result) == 6 and sum(len(row["claims"]) for row in result.values()) == 7
    assert all("error" not in c for row in result.values() for c in row["claims"])
    for raw in ("{}", "broken", '{"items":[],"items":[]}', '{"items":[{"id":"U99"}]}'):
        assert all("error" in row for row in judge.validate_reply(packet, raw).values())
    reply["items"][0]["claims"].pop()
    reply["items"].append(reply["items"][1])
    result = judge.validate_reply(packet, json.dumps(reply))
    assert result["U1"]["error"] == "coverage" and result["U2"]["error"] == "duplicate"
    assert "error" not in result["U3"]
    with pytest.raises(ValueError):
        judge.messages(dict(packet, answers=reply))


@pytest.mark.parametrize(("mode", "expected"), [
    ("wrong_number", "calculation"), ("wrong_basis", "calculation"), ("wrong_scope", "source"),
    ("invented", "source"), ("missing", "missing_basis"), ("unknown", "format"),
    ("wrong_unit", "calculation"), ("wrong_sign", "calculation")
])
def test_validate_details(mode, expected):
    packet, reply = g0()
    claim = reply["items"][2]["claims"][0]
    if mode == "wrong_number":
        claim["calculation"]["result_pp"] = 6
    elif mode == "wrong_basis":
        claim["basis"] = ["E1.L8"]
    elif mode == "wrong_scope":
        packet["evidence"]["E2"] = packet["evidence"]["E1"]
        claim["basis"] = ["E2.L7"]
    elif mode == "invented":
        claim["basis"] = ["E1.L70"]
    elif mode == "missing":
        claim["basis"] = []
    elif mode == "unknown":
        claim["verdict"] = "pass"
    else:
        claim["span"] = packet["items"][2]["text"] = "提高 5%" if mode == "wrong_unit" else "下降5个百分点"
    result = judge.validate_reply(packet, json.dumps(reply))
    assert result["U3"]["claims"][0]["error"] == expected


def test_merge_and_unverified_are_accounted_for():
    packet, reply = g0()
    claims = reply["items"][0]["claims"]
    claims[0]["span"] += claims.pop()["span"]
    reply["items"][2]["claims"][0]["calculation"]["result_pp"] = 6
    _, key = trial.load_cases()
    score = trial.score(key, {"G0":judge.validate_reply(packet, json.dumps(reply))})
    assert score["model"]["false_accept"] == [1, 12]
    assert score["model"]["pending"] == [17, 24]
    assert score["checked"]["pending"] == [18, 24]
    assert score["rows"][1]["split_changed"]
    assert score["rows"][1]["checked"] == "pass"


def test_demo_and_replay(tmp_path):
    cases, key = trial.load_cases()
    assert trial.fingerprint(cases) == trial.APPROVED
    assert trial.demo(cases, key)["checked"] == {
        "false_accept":[1, 12], "false_reject":[1, 12], "pending":[1, 24]}
    assert trial.replay(cases, key, tmp_path)["checked"]["pending"] == [24, 24]
    (tmp_path/"G0.json").write_text(json.dumps(g0()[1]), encoding="utf8")
    assert trial.replay(cases, key, tmp_path)["checked"]["pending"] == [17, 24]


def test_coverage_and_arithmetic_are_not_semantic_guarantees():
    packet, reply = g0()
    # 即使行号真实，「只跑一次」仍可能被误读。正常记录为误放，不能替裁判改答案。
    reply["items"][0]["claims"][1].update(verdict="supported", reason="只提到一个测试集。")
    unit = packet["items"][2]
    unit["text"] = "80% → 85%，提升 6 个百分点"
    reply["items"][2]["claims"] = [dict(span=unit["text"], verdict="supported",
                                          basis=["E1.L7"], reason="数字出现过。")]
    result = judge.validate_reply(packet, json.dumps(reply))
    assert result["U1"]["claims"][1]["verdict"] == "supported"
    assert result["U3"]["warning"] == "arithmetic"


def test_no_request_for_oversized_or_incomplete_packet():
    packet, _ = g0()
    packet["evidence"]["E1"]["lines"]["L1"] = "长" * 120001
    with pytest.raises(ValueError, match="超长"):
        judge.review(packet, lambda _: pytest.fail("不应发送超长材料"))
    packet["evidence"].clear()
    with pytest.raises(ValueError, match="范围"):
        judge.review(packet, lambda _: pytest.fail("不应发送缺少原文的条目"))


def test_batch_isolated_and_capped(tmp_path):
    cases, key = trial.load_cases()
    secret = "fake-credential-for-tests"
    calls = []

    def transport(host, port, path, token, payload):
        assert (host, port, path, token) == ("api.deepseek.com", 443, "/chat/completions", secret)
        assert "tools" not in payload and payload["max_tokens"] == trial.MAX_OUTPUT
        assert [m["role"] for m in payload["messages"]] == ["system", "user"]
        packet = json.loads(payload["messages"][1]["content"])
        assert packet == cases[f"G{len(calls)}"]
        calls.append(packet)
        rows = [dict(id=u["id"], claims=[dict(span=u["text"], verdict="insufficient", basis=[],
                                              reason="模拟返回")]) for u in packet["items"]]
        choice = {"finish_reason":"stop","message":{"content":json.dumps({"items":rows})}}
        return 200, json.dumps({"choices":[choice],"usage":{"prompt_tokens":250,"completion_tokens":100}}).encode()

    result = trial.run_batch(cases, key, tmp_path/"ok", Probe(secret, transport))
    assert result["status"] == "finished" and len(calls) == 6
    assert result["scores"]["checked"]["false_reject"] == [12, 12]
    assert result["scores"] == trial.replay(cases, key, tmp_path/"ok")
    assert all(secret not in f.read_text(encoding="utf8") for f in (tmp_path/"ok").iterdir())
    with pytest.raises(FileExistsError):
        trial.run_batch(cases, key, tmp_path/"ok", Probe(secret, transport))
    result = trial.run_batch(cases, key, tmp_path/"limit", Probe(secret, transport, prior_cost=LIMIT))
    assert result["status"] == "budget" and len(calls) == 6
    cases["G0"]["items"][0]["text"] = "替换为非试测材料"
    with pytest.raises(ValueError, match="外发"):
        trial.run_batch(cases, key, tmp_path/"changed", Probe(secret, transport))


@pytest.mark.parametrize("case", ["timeout", "key", "truncated", "status"])
def test_no_retry_for_uncertain_response(tmp_path, case):
    secret = "only-for-local-tests"
    def transport(*_):
        if case == "timeout":
            raise TimeoutError
        if case == "status":
            return 402, b""
        choice = {"finish_reason":"length" if case=="truncated" else "stop",
                  "message":{"content":secret if case=="key" else "{}"}}
        return 200, json.dumps({"choices":[choice],"usage":{"prompt_tokens":250,"completion_tokens":100}}).encode()
    report = trial.run_batch(*trial.load_cases(), tmp_path/"trial", Probe(secret, transport))
    assert report["status"] == "stopped" and len(report["requests"]) == 1
    assert report["scores"]["checked"]["pending"] == [24, 24]
    assert secret not in (tmp_path/"trial"/"report.json").read_text(encoding="utf8")


def test_resume_uses_billed_answer_once_and_keeps_strict_score(tmp_path):
    cases, key = trial.load_cases()
    previous = tmp_path / "first"
    previous.mkdir()
    malformed = b'{"items":[{"id":"U1":{"claims":[]}}]}'
    (previous / "G0.json").write_bytes(malformed)
    report = dict(status="stopped", model="deepseek-flash", mode="live", prior_micro_cny=100,
                  cases_sha256=trial.APPROVED, prompt_sha256=trial.hashlib.sha256(judge.PROMPT.encode()).hexdigest(),
                  requests=[dict(group="G0", usage_state="complete", input_tokens=12, output_tokens=6, total_tokens=18)],
                  scores=trial.replay(cases, key, previous))
    original = json.dumps(report).encode()
    (previous / "report.json").write_bytes(original)
    sent = []

    def transport(host, port, path, token, payload):
        packet = json.loads(payload["messages"][1]["content"])
        sent.append(next(g for g, x in cases.items() if x == packet))
        # 一组返回格式错误，但用量明确。仍应采集后续组，不再请求该组。
        choice = {"finish_reason":"stop", "message":{"content":malformed.decode()}}
        return 200, json.dumps({"choices":[choice],"usage":{"prompt_tokens":25,"completion_tokens":10}}).encode()

    resume = trial.prior_answers(cases, key, previous, 100)
    out = tmp_path / "merged"
    probe = Probe("mock-only-local", transport, prior_cost=100)
    merged = trial.run_batch(cases, key, out, probe, resume=resume)
    assert sent == ["G1", "G2", "G3", "G4", "G5"] and merged["reused_groups"] == ["G0"]
    assert merged["requests"][0] == report["requests"][0] and len(merged["requests"]) == 6
    assert (previous / "report.json").read_bytes() == original and (out / "G0.json").read_bytes() == malformed
    assert merged["status"] == "partial" and merged["scores"] == trial.replay(cases, key, out)
    assert merged["scores"]["checked"]["pending"] == [24, 24]
    with pytest.raises(ValueError):
        trial.prior_answers(cases, key, previous, 101)
    with pytest.raises(ValueError):
        trial.prior_answers(cases, key, out, 100)
    (previous / "G1.json").write_bytes(malformed)
    with pytest.raises(ValueError):
        trial.prior_answers(cases, key, previous, 100)
