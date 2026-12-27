"""研究助手的十一项工具。论文使用本轮代号，所有者、入库批次与文件路径均由后端决定。"""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from app.accounts.schemas import Input

Id = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,100}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ListPapers(Input):
    """在本轮范围内按题名查找论文。返回本轮 paper_ref，列表不能当作结论依据。"""

    keyword: str = Field("", max_length=200)
    offset: int = Field(0, ge=0)
    limit: int = Field(20, ge=1, le=50)


class LibrarySearch(Input):
    """跨论文查证。locate 查出处，discover 按篇找候选，compare 逐篇独立排名。范围内默认全部。"""

    question: Text
    strategy: Literal["locate", "discover", "compare"]
    paper_refs: list[Id] | None = Field(None, min_length=1)
    top_k: int | None = Field(None, ge=1, le=10)
    paper_limit: int | None = Field(None, ge=1, le=20)
    per_paper_k: int | None = Field(None, ge=1, le=5)

    @model_validator(mode="after")
    def check_limits(self):
        key = {"locate":"top_k", "discover":"paper_limit", "compare":"per_paper_k"}[self.strategy]
        if any(getattr(self, name) is not None and name != key for name in ("top_k","paper_limit","per_paper_k")):
            raise ValueError("数量单位与检索策略不符")
        return self


class PaperInput(Input):
    paper_ref: Id | None = Field(None, description="多篇时必填。使用本轮论文代号。")


class Inspect(PaperInput):
    """浏览论文题名、摘要和章节 ID。全面分析或新建演示时先看结构。"""

    offset: int = Field(0, ge=0, le=100000)
    limit: int = Field(40, ge=1, le=60)


class Search(PaperInput):
    """用关键词在当前论文中查证据。英文论文宜用英文术语。无结果可换词或定向阅读。"""

    question: Text
    top_k: int = Field(5, ge=1, le=10)


class ReadPaper(PaperInput):
    """用真实 section_id 或 chunk_id 精读原文。二选一，长文可按 next_offset 继续。"""

    section_id: Id | None = None
    chunk_id: Id | None = None
    offset: int = Field(0, ge=0, le=3000000)
    limit: int = Field(5000, ge=100, le=10000)

    @model_validator(mode="after")
    def one(self):
        if bool(self.section_id) == bool(self.chunk_id):
            raise ValueError("请选择一个原文位置")
        return self


class Compute(Input):
    """只在无网络 Docker 沙箱内做计算或绘图。用 print 或输出当前目录的 PNG、JSON、CSV、TXT。"""

    code: str = Field(min_length=1, max_length=24000)


class ListFiles(Input):
    """列出本对话可用的文件和版本。修改旧演示时先找对应的 plan 源稿。"""

    limit: int = Field(30, ge=1, le=60)
    offset: int = Field(0, ge=0, le=100000)


class ReadFile(Input):
    """按文件 ID 读取本对话内的文本、大纲、报告、数据或结构化源稿。"""

    artifact_id: Id
    offset: int = Field(0, ge=0, le=10000000)
    limit: int = Field(6000, ge=100, le=12000)


Page = Annotated[int, Field(ge=1, le=30)]


class Edit(Input):
    """页码从 1 开始。用户给了原文才填写 value，开放改写省略它。"""

    page: Page
    field: Literal["title", "lead", "speaker_notes"]
    value: str | None = Field(None, min_length=1, max_length=3000)


class Plan(Input):
    """委派规划子助手生成结构化演示稿和大纲。修改已有演示必须传对应 plan 源稿的 ID。"""

    objective: str = Field(min_length=1, max_length=5000)
    duration_minutes: int | None = Field(None, ge=5, le=120)
    audience: str | None = Field(None, min_length=1, max_length=200)
    source_artifact_id: Id | None = None
    delivery_hint: Literal["unspecified", "outline", "html"] = Field(
        "unspecified", description="仅提议本轮明确指定的形式，未指定时由系统判断。")
    edits: list[Edit] = Field(default_factory=list, max_length=30)
    protected_pages: list[Page] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def check_changes(self):
        keys = {(e.page, e.field) for e in self.edits}
        if len(keys) != len(self.edits) or len(set(self.protected_pages)) != len(self.protected_pages):
            raise ValueError("页码或修改字段重复")
        if any(e.page in self.protected_pages for e in self.edits):
            raise ValueError("受保护页面不能同时修改")
        return self


class Render(Input):
    """从已有 plan 源稿的 ID 渲染独立离线 HTML。完成后检查该 HTML。"""

    plan_artifact_id: Id


class Preview(Input):
    """用浏览器检查已生成的 HTML 的翻页、布局及交互，并生成报告和截图。"""

    html_artifact_id: Id


# 每项工具只有一个输入定义，同时用于向模型声明和在执行前严格校验参数。
TOOLS = {
    "list_papers": (ListPapers, "查看本轮论文目录"),
    "search_library": (LibrarySearch, "跨篇检索论文证据"),
    "inspect_paper": (Inspect, "浏览论文结构"),
    "search_paper": (Search, "检索论文证据"),
    "read_paper": (ReadPaper, "阅读论文原文"),
    "execute_python": (Compute, "在 Docker 中计算"),
    "list_artifacts": (ListFiles, "查找会话成果"),
    "read_artifact": (ReadFile, "读取会话成果"),
    "plan_presentation": (Plan, "规划演示与大纲"),
    "render_presentation": (Render, "渲染离线演示"),
    "preview_presentation": (Preview, "检查演示版式和交互"),
}
CHILD = {"inspect_paper", "search_paper", "read_paper", "read_artifact", "execute_python"}


WRITES = {"execute_python", "plan_presentation", "render_presentation", "preview_presentation"}


Capability = Literal["paper_inspection", "evidence_retrieval", "artifact_access",
                     "computation", "presentation_planning", "presentation_delivery"]
CAPABILITIES: dict[str, Capability] = {
    "list_papers": "paper_inspection", "inspect_paper": "paper_inspection",
    "search_paper": "evidence_retrieval", "search_library": "evidence_retrieval",
    "read_paper": "evidence_retrieval", "execute_python": "computation",
    "list_artifacts": "artifact_access", "read_artifact": "artifact_access",
    "plan_presentation": "presentation_planning", "render_presentation": "presentation_delivery",
    "preview_presentation": "presentation_delivery",
}


def definitions(child=False, *, allowed_writes=None, capabilities=None):
    """阶段能力只能缩小当前角色的工具集合。未指定时沿用原执行器行为。"""
    return [{"type": "function", "function": {
        "name": name, "description": spec.__doc__, "parameters": spec.model_json_schema(),
    }} for name, (spec, _) in TOOLS.items()
        if capabilities is None or CAPABILITIES[name] in capabilities
        if (name in CHILD if child else allowed_writes is None or name not in WRITES or name in allowed_writes)]
