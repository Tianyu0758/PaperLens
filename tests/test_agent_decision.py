"""结构化计划的依赖、交付约束和工具能力边界。"""

import pytest
from pydantic import ValidationError

from app.agents.agent_tools import TOOLS, definitions
from app.routing.schemas import AgentDecision, CAPABILITIES

LOOK = dict(id="read", name="查证", goal="找到论文依据", depends_on=[],
            required_capabilities=["evidence_retrieval"], accept="取得有效证据")
ANSWER = dict(id="answer", name="解释", goal="解释 Encoder", depends_on=["read"],
              required_capabilities=[], accept="附原文出处")
BASE = dict(action="start", goal="解释 Encoder", focus_policy="keep",
            deliveries=["answer"], stages=[LOOK,ANSWER])


def test_plan_roundtrip_and_capabilities():
    decision = AgentDecision.model_validate(BASE)
    assert AgentDecision.model_validate_json(decision.model_dump_json()) == decision
    assert set(CAPABILITIES) == set(TOOLS)
    def names(**kw):
        return {t["function"]["name"] for t in definitions(**kw)}
    tools = names(capabilities=decision.stages[0].required_capabilities)
    assert tools == {"search_paper","read_paper","search_library"}
    assert not names(capabilities=["presentation_delivery"], allowed_writes=set())
    assert not names(child=True, capabilities=["presentation_delivery"])
    assert not names(capabilities=[])


@pytest.mark.parametrize("changes", [
    {"stages":[]}, {"stages":[LOOK,LOOK]}, {"stages":[ANSWER]},
    {"stages":[dict(LOOK, depends_on=["answer"]),ANSWER]},
    {"stages":[dict(LOOK, required_capabilities=["unknown"])]},
    {"deliveries":["outline","html"]}, {"deliveries":["inherit","answer"]},
    {"action":"resume"}, {"action":"revise","target_task_id":"T1"},
    {"action":"status","target_task_id":"T1","deliveries":["html"]},
    {"stages":[dict(LOOK,required_capabilities=["presentation_delivery"])]},
    {"first_action":{"tool":"render_presentation","arguments":{}}},
    {"first_action":{"tool":"search_paper","arguments":{"question":"Encoder","top_k":100}}},
    {"untrusted_override":True},
])
def test_reject_invalid_plan(changes):
    with pytest.raises(ValidationError):
        AgentDecision.model_validate({**BASE,**changes})
