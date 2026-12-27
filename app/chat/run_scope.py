"""按账号冻结每轮论文与批次，显式目标等候切换，探索任务记录跳过的来源。"""

import json
import re
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, model_validator

from app.chat.chat_schema import Identifier, Selection
from app.rag.store import Scope
from app.accounts.schemas import Input


class Target(Input):
    paper_id: Identifier
    ingestion_id: Identifier


class Skipped(Input):
    paper_id: Identifier
    reason: Literal["switching", "version_changed", "unavailable"]


class Snapshot(Input):
    format_version: Literal[1] = 1
    scope_revision: int = Field(ge=1)
    scope_mode: Literal["auto", "selected", "library"]
    coverage: Literal["required", "explore"]
    targets: list[Target] = Field(min_length=1)
    required_paper_ids: list[Identifier]
    skipped: list[Skipped] = Field(default_factory=list)
    strategy: Literal["locate", "compare", "discover"] = "locate"
    requested_strategy: Literal["auto", "locate", "compare", "discover"] = "auto"
    requested_ids: list[Identifier] = Field(default_factory=list)

    @property
    def pairs(self):
        return {item.paper_id: item.ingestion_id for item in self.targets}

    @property
    def required(self):
        ids = set(self.required_paper_ids)
        return [item for item in self.targets if item.paper_id in ids]

    @model_validator(mode="after")
    def check_pairs(self):
        targets = set(self.pairs)
        required = set(self.required_paper_ids)
        skipped = {s.paper_id for s in self.skipped}
        if (len(targets) != len(self.targets) or len(skipped) != len(self.skipped) or targets & skipped
                or len(required) != len(self.required_paper_ids) or not required <= targets
                or (self.coverage == "required" and required != targets)
                or (self.coverage == "explore" and required)):
            raise ValueError("任务范围与必须检索的论文不一致")
        return self

    def ready(self, rows):
        """目标全部就绪才能开跑。候选撤销或被其他版本替换时，原请求不可改绑。"""
        waiting = False
        for target in self.required:
            row = rows.get(target.paper_id)
            if row and row.active_ingestion_id == target.ingestion_id:
                continue
            if not row or not row.switch_mode or row.pending_ingestion_id != target.ingestion_id:
                raise HTTPException(409, "原定的论文或版本已不可用。")
            waiting = True
        return not waiting


class SourceState(Input):
    reading: list[Target] = Field(default_factory=list)
    used: list[Target] = Field(default_factory=list)
    skipped: list[Skipped] = Field(default_factory=list)


def compatible(sources, allowed):
    """旧问答须能追溯到当前允许的全部版本，混合记录不能拆开复用。"""
    return bool(sources) and all(allowed.get(src["paper_id"]) == src["ingestion_id"] for src in sources)


def dependencies(row):
    state = json.loads(row["source_state_json"] or "{}")
    return state.get("used") or json.loads(row["scope_snapshot_json"] or "{}").get("targets", [])


def summary_sources(db, chat):
    """旧版第一阶段摘要可从覆盖的成功轮次还原来源。跨模型或来源残缺时不猜。"""
    if chat["summary_sources_json"]:
        return json.loads(chat["summary_sources_json"])
    if not chat["context_summary"] or chat["context_epoch"] != 1 or chat["scope_revision"] != 1:
        return []
    rows = db.execute("""SELECT turn_index,scope_snapshot_json,source_state_json FROM runs
                         WHERE session_id=? AND context_epoch=1 AND status='completed'
                         AND turn_index<=? ORDER BY turn_index""",
                      (chat["session_id"], chat["summary_through_turn"]))
    covered, sources = 0, {}
    for row in rows:
        refs = dependencies(row)
        if not refs:
            return []
        covered = row["turn_index"]
        for ref in refs:
            sources[ref["paper_id"], ref["ingestion_id"]] = ref
    return list(sources.values()) if covered == chat["summary_through_turn"] else []


class RunSources:
    """每轮独立维护实际接触的版本。读取期间登记短期占用，交给模型后保护至终态。"""

    def __init__(self, papers, store, job):
        self.papers, self.store, self.job = papers, store, job
        self.owner = job["user_id"]
        self.snap = Snapshot.model_validate_json(job["scope_snapshot_json"])
        self.state = SourceState.model_validate_json(job["source_state_json"] or "{}")
        self.pairs = self.snap.pairs
        self.required = set(self.snap.required_paper_ids)

    def active(self, ids=None):
        ids = set(self.pairs if ids is None else ids)
        if not ids <= self.pairs.keys():
            raise HTTPException(404, "论文不在本轮范围。")
        rows = self.papers.store.available(self.owner, ids)
        held = self.required | {t.paper_id for t in self.state.used + self.state.reading}
        excluded = {s.paper_id for s in self.state.skipped}
        for pid in sorted(ids):
            row = rows.get(pid)
            if pid in excluded:
                rows.pop(pid, None)
                continue
            if row and row.active_ingestion_id == self.pairs[pid] and (pid in held or not row.switch_mode):
                continue
            if pid in held:
                raise HTTPException(409, "本轮依赖的论文版本已失效。")
            rows.pop(pid, None)
            reason = "unavailable" if not row else ("switching" if row.switch_mode else "version_changed")
            self.state.skipped.append(Skipped(paper_id=pid, reason=reason))
        return rows

    def check(self):
        self.active(self.required | {t.paper_id for t in self.state.used})

    def begin(self, ids=None):
        ids = set(self.pairs if ids is None else ids)
        with self.papers.batch_guard(self.owner, ids):
            rows = self.active(ids)
            self.state.reading = [t for t in self.snap.targets if t.paper_id in rows]
            self.store.track(self.job, self.state)
            if not rows:
                raise HTTPException(409, "指定版本已不可用。")
            return rows

    def end(self, delivered):
        used = {t.paper_id for t in self.state.used} | set(delivered)
        if not used <= self.pairs.keys():
            raise HTTPException(409, "来源超出任务范围。")
        self.state.used = [t for t in self.snap.targets if t.paper_id in used]
        self.state.reading = []
        self.store.track(self.job, self.state)

    def history(self):
        with self.papers.batch_guard(self.owner, self.pairs):
            available = self.active()
            allowed = {pid: self.pairs[pid] for pid in available}
            if not allowed:
                raise HTTPException(409, "本轮没有可用版本。")
            summary, before, pairs, used = self.store.history(self.job, allowed)
            self.end(used)
            return summary, before, pairs


def from_session(chat):
    return Selection(scope_mode=chat["scope_mode"], focus_paper_id=chat["focus_paper_id"],
                     selected_paper_ids=json.loads(chat["selected_paper_ids_json"]))


def check_selection(papers, owner, selection):
    ids = set(selection.selected_paper_ids)
    if selection.focus_paper_id:
        ids.add(selection.focus_paper_id)
    if ids and papers.store.available(owner, ids).keys() != ids:
        raise HTTPException(404, "所选论文不存在或尚未就绪。")


def resolve_ids(papers, owner, selection, data, question):
    """先确定用户许可的上限，再解析本次明确的子集。指代不清时不能自动扩大。"""
    explicit = set(data.target_paper_ids)
    selected = set(selection.selected_paper_ids)
    if len(explicit) != len(data.target_paper_ids) or (selected and not explicit <= selected):
        raise HTTPException(422, "目标论文重复或超出本次会话范围。")
    strategy = data.strategy
    if strategy in ("auto", "locate"):
        local = re.search(r"这篇|该论文|该文|本篇|本文|\bthis paper\b", question, re.I)
        multiple = re.search(r"全库|全部论文|论文库|其他论文|其它论文|那篇|其他研究|另[一二两三四五\d]篇|逐篇|每篇|\bother papers?\b", question, re.I)
        if not explicit and local and not multiple:
            # “这篇论文对比了哪些方法”仍是单篇问题，先处理指代，再识别比较意图。
            if selection.focus_paper_id:
                return [selection.focus_paper_id], True, "locate"
            if len(selected) != 1:
                raise HTTPException(409, "请先选择“这篇”指的是哪篇论文。")
            return sorted(selected), True, "locate"
    if strategy == "auto":
        if re.search(r"逐篇|每篇|分别|比较|对比|\bcompare\b", question, re.I):
            strategy = "compare"
        elif re.search(r"哪些|还有哪|相关研究|哪些文献|\bwhich papers\b", question, re.I):
            strategy = "discover"
        else:
            strategy = "locate"
    ids = explicit or selected
    if not explicit and selection.scope_mode != "library" and strategy == "locate":
        focused = selection.focus_paper_id
        if not ids and focused and not re.search(r"全库|全部论文|论文库", question):
            ids = {focused}
    required = bool(ids) or strategy == "compare"
    if not ids:
        ids = set(papers.store.available(owner))
    if not ids:
        raise HTTPException(409, "尚无可检索论文，请先完成入库。")
    return sorted(ids), required, strategy


def freeze(papers, owner, selection, data, ids, required, strategy):
    """调用方持有所有相关锁槽，直至快照及任务写入同一个事务。"""
    rows = papers.store.available(owner, ids)
    for row in rows.values():
        if row.pending_ingestion_id:
            papers.on_ready(Scope(owner, row.paper_id, row.pending_ingestion_id))
    if any(row.pending_ingestion_id for row in rows.values()):
        rows = papers.store.available(owner, ids)
    targets, skipped = [], []
    for pid in ids:
        row = rows.get(pid)
        if not row and required:
            raise HTTPException(404, "所选论文不存在或尚未就绪。")
        if not row or (not required and row.switch_mode):
            skipped.append(Skipped(paper_id=pid, reason="switching" if row else "unavailable"))
            continue
        batch = row.pending_ingestion_id if row.switch_mode else row.active_ingestion_id
        targets.append(Target(paper_id=pid, ingestion_id=batch))
    if not targets:
        raise HTTPException(409, "论文正在切换版本或暂不可用，请稍后重试。")
    snapshot = Snapshot(scope_mode=selection.scope_mode, scope_revision=data.scope_revision,
                        targets=targets, skipped=skipped, coverage="required" if required else "explore",
                        required_paper_ids=ids if required else [], strategy=strategy,
                        requested_strategy=data.strategy, requested_ids=sorted(data.target_paper_ids))
    return snapshot, not snapshot.ready(rows)
