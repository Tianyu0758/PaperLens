"""生成前共享证据约束。生成后按字段检查来源与明确的百分比算式，独立核验只读取脱敏编号。"""

from dataclasses import dataclass
from decimal import Decimal
import re

from app.presentation.presentation_schema import Presentation


EVIDENCE_RULES = """
标题、正文、图解、图表和讲者备注遵守同一证据边界。每个事实对照所引原文，复句逐项核对。
当前片段未说明时保留未知，不得改写成作者未做、只做一次或结果不显著。仅使用一个测试集不说明重复次数。
比较前核对方法、指标、数据集和单位。百分数之差用百分点，相对变化以基线为分母。不得借用其他指标的 p 值。
区分论文结论和讨论建议，提问也要检查事实前提。修改时保留用户指定原句，不能改动范围外的内容。"""

NUMBER = r"[0-9]{1,6}(?:\.[0-9]{1,10})?"
# 只处理同一句明示起点、终点、方向与差值的写法，不能推断未标明的图表顺序。
_CHANGE = re.compile(
    rf"(?<![.\d+-])({NUMBER})\s*[%％]\s*(?:→|->|提升到|提高到|降至|上升至|到|至)\s*"
    rf"({NUMBER})\s*[%％]\s*[,，、]?\s*(相对)?(提升|提高|增加|上升|下降|降低|减少)了?\s*"
    rf"({NUMBER})\s*(个百分点|[%％])"
)


def arithmetic_issue(text):
    """显式差值与原句冲突时提示复核。不猜测模糊的 %，相对变化按原文展示精度比较。"""
    for a, b, relative, direction, value, unit in _CHANGE.findall(text):
        start, end, expected = Decimal(a), Decimal(b), Decimal(value)
        actual = end - start
        if direction in ("下降", "降低", "减少"):
            actual = -actual
        if unit != "个百分点":
            if not relative:
                continue
            if not start:
                return True
            actual = actual * 100 / start
        elif relative:
            return True
        if actual.quantize(expected) != expected:
            return True
    return False


@dataclass(frozen=True)
class Fragment:
    slide: str
    field: str
    text: str
    refs: tuple[str, ...]


def fragments(deck: Presentation):
    """页码变化不影响定位。图表使用自己的引文，文字和图片像素的核验分开。"""
    for name in ("title", "subtitle"):
        if text := getattr(deck, name):
            yield Fragment("", name, text, ())
    for s in deck.slides:
        refs = tuple(s.evidence_ids)
        for name in ("title", "lead", "speaker_notes", "image_caption", "left_title", "right_title"):
            if name in ("left_title", "right_title") and s.template != "comparison":
                continue
            if text := getattr(s, name):
                yield Fragment(s.slide_id, name, text, refs)
        for name in ("bullets", "left", "right"):
            for i, text in enumerate(getattr(s, name)):
                if text:
                    yield Fragment(s.slide_id, f"{name}[{i}]", text, refs)
        if s.flow:
            for i, node in enumerate(s.flow.nodes):
                for name in ("label", "detail"):
                    if text := getattr(node, name):
                        yield Fragment(s.slide_id, f"flow.nodes[{i}].{name}", text, refs)
            for i, edge in enumerate(s.flow.edges):
                if edge.label:
                    yield Fragment(s.slide_id, f"flow.edges[{i}].label", edge.label, refs)
        if chart := s.chart:
            chart_refs = tuple(chart.evidence_ids)
            if chart.title:
                yield Fragment(s.slide_id, "chart.title", chart.title, chart_refs)
            for i, series in enumerate(chart.series):
                for j, (category, value) in enumerate(zip(chart.categories, series.values, strict=True)):
                    text = f"{category} · {series.name} {value}{chart.unit}"
                    yield Fragment(s.slide_id, f"chart.series[{i}].values[{j}]", text, chart_refs)


def check_sources(deck, pairs, catalog=None):
    """论文与批次必须同时匹配。保存时再与本轮实际取回的原文核对。"""
    for e in deck.evidence:
        if not e.ingestion_id or pairs.get(e.paper_id) != e.ingestion_id:
            raise ValueError("证据不在当前论文批次内")
        if catalog is not None:
            original = catalog.get(e.evidence_id)
            if not original or (e.paper_id, e.ingestion_id, e.text) != (
                original.paper_id, original.ingestion_id, original.text
            ):
                raise ValueError("源稿引用与已取回原文不一致")


def inspect_facts(deck, pairs, catalog=None):
    """归属异常沿用原有失败处理。算术疑点只记录位置，由观察模式复核。"""
    check_sources(deck, pairs, catalog)
    return [(f.slide, f.field) for f in fragments(deck) if arithmetic_issue(f.text)]


def review_packet(deck, pairs):
    """从已授权源稿构建只读请求。只传所引证据一次，位置表及实际 ID 留在本机。"""
    check_sources(deck, pairs)
    catalog = {e.evidence_id: e for e in deck.evidence}
    aliases, evidence, locations, items = {}, {}, {}, []
    for f in fragments(deck):
        uid = f"U{len(items)+1}"
        locations[uid] = (f.slide, f.field)
        for ref in f.refs:
            if ref not in aliases:
                alias = aliases[ref] = f"E{len(aliases)+1}"
                lines = catalog[ref].text.split("\n")
                evidence[alias] = {"lines": {f"L{i}": t for i, t in enumerate(lines, 1)}}
        items.append(dict(id=uid, field=f.field, text=f.text, refs=[aliases[r] for r in f.refs]))
    return {"items": items, "evidence": evidence}, locations
