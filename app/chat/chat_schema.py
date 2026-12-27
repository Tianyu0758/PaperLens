"""对话与任务的请求格式。数据库结构由独立的迁移脚本管理。"""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from app.accounts.schemas import Input

Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,100}$")]


class Selection(Input):
    """前端只选择论文，不提交账号和入库版本。"""

    scope_mode: Literal["auto", "selected", "library"] = "auto"
    selected_paper_ids: list[Identifier] = Field(default_factory=list)
    focus_paper_id: Identifier | None = None

    @model_validator(mode="after")
    def validate_scope(self):
        ids = self.selected_paper_ids
        if (self.scope_mode == "selected") != bool(ids) or len(set(ids)) != len(ids):
            raise ValueError("指定范围须有论文且不能重复，其他模式不接受论文列表")
        if self.focus_paper_id and (self.scope_mode == "library" or (ids and self.focus_paper_id not in ids)):
            raise ValueError("关注的论文不在允许范围内")
        return self

    @property
    def single(self):
        if self.scope_mode == "auto":
            return self.focus_paper_id
        return self.selected_paper_ids[0] if len(self.selected_paper_ids) == 1 else None


class NewSession(Selection):
    paper_id: Identifier | None = None
    title: Title | None = None

    @model_validator(mode="after")
    def legacy_fields(self):
        if self.paper_id and self.model_fields_set & set(Selection.model_fields):
            raise ValueError("不能同时指定旧版和新版范围")
        return self

    def selection(self):
        if self.paper_id:
            return Selection(scope_mode="selected", selected_paper_ids=[self.paper_id], focus_paper_id=self.paper_id)
        return Selection.model_validate(self.model_dump(include=set(Selection.model_fields)))


class ChangeScope(Selection):
    scope_revision: int = Field(ge=1, le=2**63-1)


class Rename(Input):
    title: Title


class Attempt(Input):
    request_id: Identifier
    scope_revision: int = Field(default=1, ge=1, le=2**63-1)
    strategy: Literal["auto", "locate", "discover", "compare"] = "auto"
    target_paper_ids: list[Identifier] = Field(default_factory=list, min_length=1)
    model_config_id: Identifier
    model_config_revision: int = Field(ge=1, le=2**31-1)
    context_epoch: int = Field(ge=1, le=2**31-1)
    confirm_key_change: bool = False
    confirm_charge: bool = False


class Question(Attempt):
    focus_run_id: Identifier | None = None
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    mode: Literal["auto", "qa", "agent"] = "auto"
