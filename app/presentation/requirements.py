"""从本轮用户表达确定演示边界。模型可提出参数，只有后端能确定来源、交付依据和允许修改的字段。"""

import re
from dataclasses import dataclass
from typing import Literal

from pydantic import Field, model_validator

from app.accounts.schemas import Input


class Source(Input):
    plan_id: str = Field(min_length=1)
    deck_id: str = Field(min_length=1)
    revision: int = Field(ge=1)


class Delivery(Input):
    kind: Literal["outline", "html"]
    basis: Literal["explicit", "initial_default", "inherit", "confirmed"]
    from_run_id: str | None = None


class Goals(Input):
    时长分钟: int | None = Field(None, ge=5, le=120)
    听众: str | None = Field(None, min_length=1, max_length=200)


class Change(Input):
    slide_id: str
    field: Literal["title", "lead", "speaker_notes"]
    value: str | None = None


class EditScope(Input):
    mode: Literal["only", "general"]
    fields: list[Change] = Field(default_factory=list)
    slide_ids: list[str] = Field(default_factory=list)
    protected_slide_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent(self):
        ids = set(self.slide_ids)
        if ((self.mode == "only") != bool(ids) or ids.intersection(self.protected_slide_ids)
                or any(c.slide_id not in ids for c in self.fields)):
            raise ValueError("修改范围不一致")
        return self


class PresentationSpec(Input):
    schema_version: Literal[1]
    action: Literal["create", "revise", "render_existing"]
    source: Source | None = None
    delivery: Delivery
    goals: Goals = Field(default_factory=Goals)
    edit: EditScope | None = None

    @model_validator(mode="after")
    def consistent(self):
        d = self.delivery
        if ((self.source is None) != (self.action == "create")
                or (self.edit is not None) != (self.action == "revise")
                or (d.basis == "confirmed") != bool(d.from_run_id)
                or (d.basis == "confirmed" and self.action != "render_existing")
                or (d.basis == "inherit" and self.action != "revise")
                or (d.basis == "initial_default" and (self.action != "create" or d.kind != "outline"))
                or (self.action == "render_existing" and (d.kind != "html" or self.goals != Goals()))):
            raise ValueError("交付要求与操作不一致")
        return self


FIELDS = {"标题":"title", "导语":"lead", "讲者备注":"speaker_notes", "讲稿":"speaker_notes", "备注":"speaker_notes"}
QUOTES = {"“":"”", "「":"」", "『":"』", '"':'"', "‘":"’", "《":"》"}
ASSIGNMENT = re.compile(
    r"(?P<name>标题|导语|讲者备注|讲稿|备注)\s*(?:改为|改成|更改为|替换为|设为|调整为|换成|为(?!什么))\s*"
    r'(?P<value>“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"|‘[^’]*’|《[^》]*》|'
    r"[^，,。；;！\n]+?(?=(?:并且?|然后|再)(?:重新)?(?:生成|渲染|导出|检查)|[，,。；;！\n]|$))")


def separate_values(question):
    """先取出原文再拆分指令。标题中的标点、版本、时长及操作词不参与任务判定。"""
    values = {}

    def capture(match):
        field = FIELDS[match["name"]]
        text = match["value"].strip()
        if text and text[0] in QUOTES:
            text = text[1:-1] if text.endswith(QUOTES[text[0]]) else ""
        values.setdefault(field, []).append(text)
        return match.group()[:match.start("value")-match.start()] + "□"

    return ASSIGNMENT.sub(capture, question), values


def explicit_goals(question):
    """逐分句排除假设、问题和否定，只记录唯一明确的目标值。"""
    if re.fullmatch(r"(?:请)?清空(?:这份)?演示要求[。 ]*", question):
        return {"clear": True}
    question, _ = separate_values(question)
    durations, audiences = set(), set()
    for sentence in re.split(r"[。！；;\n]", question):
        if re.search(r"如果|假如|^\s*假设|要是|是否|吗|[?？]|还是|或者", sentence):
            continue
        for clause in re.split(r"[，,]", sentence):
            if re.search(r"不要|不必|无需|不用|别|不改|暂缓|保持|不变", clause):
                continue
            targets = re.findall(
                r"(?:改为|改成|调整为|设为|做|制作|生成|请为|时长(?:为)?)\s*(?:一份)?\s*(\d{1,3})\s*分钟", clause)
            if len(re.findall(r"\d+\s*分钟", clause)) > 1 and not re.search(r"从\s*\d+\s*分钟\s*(?:改为|改成|调整为)", clause):
                continue
            durations.update(int(n) for n in targets)
            audiences.update(re.findall(r"(?:面向|听众(?:为|改为|改成)|讲给)\s*(本科生|研究生|新生|初学者|高中生|非专业听众)", clause))
    result = {}
    if len(durations) == 1 and 5 <= min(durations) <= 120:
        result["时长分钟"] = min(durations)
    if len(audiences) == 1:
        result["听众"] = min(audiences)
    return result


@dataclass(frozen=True)
class Intent:
    mode: Literal["other", "consult", "confirm", "clarify", "make", "edit", "render"]
    delivery: str | None = None

    @property
    def required(self):
        return self.mode in ("make", "edit", "render", "confirm")


def intent(question):
    """只处理明确的制作、改稿、确认与咨询。否定和等待确认的修饰按分句识别。"""
    question, _ = separate_values(question)
    q = re.sub(r"[^\S\n]+", "", question).lower().strip("。！!\n")
    if re.fullmatch(r"可以|好[的啊]?|确认|同意|没问题|可以，继续|确认生成", q):
        return Intent("confirm")
    if re.fullmatch(r"(?:请问)?(?:这款助手|这个助手|你|paperlens)(?:都)?有什么功能[?？]?", q):
        return Intent("consult")
    if re.fullmatch(r"(?:请问)?(?:你|你们|这款助手|这个助手|paperlens)?(?:都?能|能不能|可以|是否可以|支持|会)"
                    r"(?:做什么|做哪些事|(?:生成|制作|导出|做|渲染)?(?:html|演示|汇报|大纲|幻灯片)(?:演示|汇报|文件)?(?:吗|么)?)[?？]?", q):
        return Intent("consult")
    # 只接受明确委托制作的完整问句。询问方法、询问能力和否定句不授权写稿。
    if re.fullmatch(r"(?:请问)?(?:你)?(?:能|可以|能不能|能否|可不可以)帮我"
                    r"(?:(?:把|根据|基于)这篇论文)?(?:做成|做|制作|准备|生成)"
                    r"(?:一份|一次|一个)?(?:组会)?(?:汇报|演示)(?:吗|么)?[?？]?", q):
        return Intent("make")
    if re.search(r"如果|假如|^假设|怎么|如何|为什么|是否|有什么|[?？]|吗$|仅讨论|只讨论|不执行|先讨论", q):
        return Intent("other")
    html = deferred = only = outline = False
    for part in re.split("[，,。；;！!\n]", q):
        if not part:
            continue
        negative = r"不要|不用|无需|不必|别|暂不|不需要|不生成|不要再|暂缓|等.{0,8}确认|确认后"
        if "大纲" in part or "提纲" in part:
            if not re.search(r"不要只|别只|不只|不用只|不要大纲", part):
                only |= bool(re.search(r"(?:只|仅)(?:需要|需|要|做|生成|看|给我?|输出|出|交付|保留)?(?:一份)?(?:大纲|提纲)|(?:大纲|提纲)(?:给我)?就(?:行|好|够)", part))
                outline |= bool(re.search(r"^(?:大纲|提纲)$|(?:出|给我?|规划|准备|制作|生成|做|看|要|需).{0,12}(?:大纲|提纲)", part))
        if "html" in part or "成品" in part:
            target = re.sub(r"(?:不要|不用|别)只(?:给我?|要)?(?:大纲|提纲)", "", part)
            if re.search(negative, target):
                deferred = True
            elif re.search(r"生成|导出|渲染|制作|做|输出|更新|给我|转成|转为|要|^html$", target):
                html = True
        elif re.search(r"等.{0,8}确认|确认后再", part):
            deferred = True
    if re.search(r"(?:先|暂时)?(?:不要|不用|别|暂不|无需)(?:生成|制作|做|输出|写)(?:一份)?(?:演示|汇报|大纲|提纲)", q) and not html:
        return Intent("other")
    if html and (deferred or only):
        return Intent("clarify")
    delivery = "html" if html else "outline" if only or deferred or outline else None
    # 纯否定的修改词（例如“封面不用改”）不能单独触发改稿。
    positive = re.sub(r"(?:别|不必|不要|不用|无需|先不|不)(?:修改|调整|改|动)", "", q)
    if re.search(r"改|调整|修订|替换|换成|设为|更新第|编辑|重写", positive) and re.search(
            r"页|封面|标题|演示|汇报|大纲|稿|分钟|听众|导语|备注|这版|html", q):
        return Intent("edit", delivery)
    if html and re.search(r"按.{0,12}(?:稿|版|大纲)|根据.{0,8}(?:源稿|大纲)|这版|直接渲染|已有源稿", q):
        return Intent("render", "html")
    if re.fullmatch(r"(?:请)?(?:不要|不用|别|暂不|无需)(?:生成|制作|给我|做|输出|写).{0,12}(?:汇报|演示|大纲|提纲|html)", q):
        return Intent("other")
    if html or only or outline or re.search(r"(?:写|做|出|给|制作|生成|准备|规划|设计|需要|要).{0,18}(?:汇报|演示|幻灯片|大纲|提纲)", q):
        return Intent("make", delivery)
    return Intent("other")


def number(raw):
    if raw.isdecimal():
        return int(raw) if len(raw) < 5 else 0
    digits = "零一二三四五六七八九"
    if not re.fullmatch("[一二三四五六七八九]|[一二三]?十[一二三四五六七八九]?", raw):
        return 0
    tens, sep, units = raw.partition("十")
    if not sep:
        return digits.index(raw)
    return (digits.index(tens) if tens else 1)*10 + (digits.index(units) if units else 0)


PAGE = r"第?\s*(\d+|[一二三四五六七八九十]+)\s*页"


def edit_scope(question, args, old):
    """按用户明确提到的页码定位。字段精确值直接取自原话，拒绝模型扩写。"""
    def sid(page):
        if not 1 <= page <= len(old.slides):
            raise ValueError("页码超出源稿范围")
        return old.slides[page-1].slide_id

    question, values = separate_values(question)
    protected, allowed, fields = set(), set(), []
    keep, change = set(), set()
    for part in re.split(r"[。！；;\n,，]", question):
        pages = {number(n) for n in re.findall(PAGE, part)}
        if "封面" in part:
            pages.add(1)
        keys = {key for word, key in FIELDS.items() if word in part}
        if re.search(r"(?:不用|不要|别|不|无需)(?:改|动|修改|调整)|保持|不变|保留", part):
            protected.update(pages)
            keep.update(keys)
        else:
            allowed.update(pages)
            change.update(keys)
    protected.update(args.protected_pages)
    if not allowed and (args.edits or change or keep):
        raise ValueError("请先指定要修改的页码")
    if keep & change or (keep and not change):
        raise ValueError("请明确要修改的字段和保持不变的字段")
    if allowed & protected:
        raise ValueError("页面同时被指定为修改和保留")
    if len(allowed) == 1:
        page = next(iter(allowed))
        for key in sorted(change):
            targets = values.get(key, [])
            if len(targets) > 1 or (targets and not targets[0].strip()):
                raise ValueError("请为每个字段提供一个完整的目标值")
            fields.append(Change(slide_id=sid(page), field=key, value=targets[0] if targets else None))
    for edit in args.edits:
        proposal = Change(slide_id=sid(edit.page), field=edit.field, value=edit.value)
        if not any(f.slide_id == proposal.slide_id and f.field == proposal.field
                   and (proposal.value is None or f.value == proposal.value) for f in fields):
            raise ValueError("修改建议与原话不一致")
    if len(allowed) > 1 and change:
        raise ValueError("请逐页指定需要修改的字段")
    return EditScope(mode="only" if allowed else "general", fields=fields,
                     slide_ids=[sid(p) for p in sorted(allowed)],
                     protected_slide_ids=[sid(p) for p in sorted(protected)])


def verify_edit(old, new, edit):
    """比较实际源稿。即使页面 ID 正确，也不允许顺带改动受保护的字段或引用。"""
    before = {s.slide_id:s for s in old.slides}
    after = {s.slide_id:s for s in new.slides}
    if edit.mode == "only":
        if list(before) != list(after) or any(getattr(old, k) != getattr(new, k)
                for k in ("title", "subtitle", "audience", "duration_minutes")):
            raise ValueError("不能调整顺序或整稿设置")
        changed = {sid for sid in before if before[sid] != after[sid]}
        if changed != set(edit.slide_ids):
            raise ValueError("未按指定页面修改")
        if edit.fields:
            if old.evidence != new.evidence or old.sources != new.sources:
                raise ValueError("不能修改引用")
            for sid in changed:
                keys = {f.field for f in edit.fields if f.slide_id == sid}
                if before[sid].model_dump(exclude=keys) != after[sid].model_dump(exclude=keys):
                    raise ValueError("超出指定字段")
            for f in edit.fields:
                actual = getattr(after[f.slide_id], f.field)
                if actual == getattr(before[f.slide_id], f.field) or (f.value is not None and actual != f.value):
                    raise ValueError("目标值不一致")
    protected = set(edit.protected_slide_ids)
    if edit.mode == "only":
        protected.update(set(before) - set(edit.slide_ids))
    previous = {e.evidence_id:e for e in old.evidence}
    current = {e.evidence_id:e for e in new.evidence}
    for sid in protected:
        slide = before[sid]
        if after.get(sid) != slide or list(before).index(sid) != list(after).index(sid):
            raise ValueError("受保护页面有变动")
        for eid in [*slide.evidence_ids, *(slide.chart.evidence_ids if slide.chart else [])]:
            if previous[eid] != current.get(eid):
                raise ValueError("受保护页面的引用已变化")
