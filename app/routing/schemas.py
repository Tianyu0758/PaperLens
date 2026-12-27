"""规则和主 Agent 共用的决策格式。对象代号须在执行前另行核实归属和版本。"""

from typing import Annotated, Literal
from pydantic import Field, StringConstraints, model_validator

from app.accounts.schemas import Input
from app.agents.agent_tools import CAPABILITIES, TOOLS, Capability, Id, Text

Goal = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
Delivery = Literal["answer", "outline", "html", "chart", "data", "inherit"]


class Constraints(Input):
    duration_minutes: int | None = Field(None, ge=5, le=120)
    audience: Text | None = None
    max_pages: int | None = Field(None, ge=1)
    editable_pages: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list)
    preserve_other_pages: bool = False
    emphasis: list[Text] = Field(default_factory=list)
    language: Text | None = None


class StageProposal(Input):
    id: Id
    name: Text
    goal: Goal
    depends_on: list[Id]
    required_capabilities: list[Capability]
    accept: Text


class ToolProposal(Input):
    tool: Id
    arguments: dict

    @model_validator(mode="after")
    def validate_arguments(self):
        if self.tool not in TOOLS:
            raise ValueError("未知工具")
        TOOLS[self.tool][0].model_validate(self.arguments)
        return self


class AgentDecision(Input):
    action: Literal["start", "follow_up", "resume", "revise", "render", "status", "clarify"]
    target_task_id: Id | None = None
    focus_policy: Literal["keep", "set"]
    goal: Goal
    goal_delta: Text | None = None
    source_ref: Id | None = None
    constraints: Constraints = Field(default_factory=Constraints)
    deliveries: list[Delivery] = Field(min_length=1)
    stages: list[StageProposal] = Field(min_length=1)
    first_action: ToolProposal | None = None
    clarification: Text | None = None

    @model_validator(mode="after")
    def validate_plan(self):
        if self.action == "start" and self.target_task_id:
            raise ValueError("新任务不能覆盖旧任务")
        if self.action in {"resume","follow_up","revise","render","status"} and not self.target_task_id:
            raise ValueError("缺少关联目标")
        if self.action in {"revise","render"} and not self.source_ref:
            raise ValueError("缺少稿件代号")
        if (self.action == "clarify") != bool(self.clarification):
            raise ValueError("澄清动作必须对应具体问题")
        outputs = set(self.deliveries)
        if len(outputs) != len(self.deliveries) or {"html","outline"} <= outputs:
            raise ValueError("交付要求重复或冲突")
        if "inherit" in outputs and (self.action != "revise" or len(outputs) != 1):
            raise ValueError("仅改稿可单独继承原版交付形式")
        if self.action == "render" and "html" not in outputs:
            raise ValueError("渲染必须交付 HTML")
        if self.action in {"clarify","status"} and (outputs != {"answer"} or self.first_action):
            raise ValueError("澄清和进度查询只返回说明")
        seen = set()
        for stage in self.stages:
            if stage.id in seen or not set(stage.depends_on) <= seen:
                raise ValueError("阶段重复或依赖尚未出现")
            seen.add(stage.id)
            caps = set(stage.required_capabilities)
            if self.action in {"clarify","status"} and caps:
                raise ValueError("查询进度或澄清无需模型工具")
            if "presentation_delivery" in caps and not outputs & {"html","inherit"}:
                raise ValueError("未授权渲染")
            if "presentation_planning" in caps and not outputs & {"outline","html","inherit"}:
                raise ValueError("未授权写稿")
        if self.first_action and CAPABILITIES[self.first_action.tool] not in self.stages[0].required_capabilities:
            raise ValueError("首个工具不属于首阶段能力范围")
        return self
