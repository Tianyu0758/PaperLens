"""限制阶段间交接材料、单次请求大小和摘要分段，保留原始任务约束。"""
import json
import re

from app.llm.provider import ProviderError

LIMIT_GAP = "本轮未找到作者自述的局限性。"
SUMMARY_PART = 12000
MODEL_CALLS = 48


def check_summary_budget(job, count):
    """摘要发出前先为后续回答、规划、写稿和渲染预留请求。"""
    if job.get("stage_goals"):
        reserve = len(job["stage_goals"]) + 8
    else:
        reserve = 8 if job.get("mode") == "agent" else 2
    if job.get("route_calls", 0) + count + reserve > MODEL_CALLS:
        raise ProviderError("context_budget")


def limitations(goal):
    return bool(re.fullmatch(r"(?:查找|核对|查证|查阅|核实|检索|提取|确认)?作者(?:自己)?(?:自述|指出|提到|报告|明确说明)的(?:研究)?局限性[。]?",
                             "".join(goal.split())))


def optional_gap(job, goal):
    """只对已取得其他证据的汇报放宽一项。单独要求局限性或明确要求完整覆盖时不放宽。"""
    if not limitations(goal) or not job.get("stage_evidence"):
        return False
    text = "".join(job["question"].split())
    if re.search(r"必须|务必|一定|不可缺|不能少|不能漏|不得遗漏|每一项|全部|缺一不可|必含|必需|完整覆盖|都要|都得|务求|mandatory|required|must", text, re.I):
        return False
    return not re.search("局限|不足|limitation", text, re.I) or bool(
        re.search("方法|实验|结果|结论|贡献|背景|研究问题|可选|若有|如有|如果有", text))


def handoff(job):
    return json.dumps({"结构":job.get("stage_structure"), "查证":job.get("stage_evidence", {}),
                       "缺口":job.get("stage_gaps", [])}, ensure_ascii=False, separators=(",",":"))


def excerpts(rows, compare=False):
    """比较时每篇至少留一个定位。长摘录保留首尾，并明确提示中间省略。"""
    if compare:
        by_paper = {}
        for row in rows:
            by_paper.setdefault(row["paper_ref"], row)
        selected = list(by_paper.values())
    else:
        selected = rows[:3]
    result = []
    for row in selected:
        text = row["text"]
        result.append({"evidence_id":row["evidence_id"], "paper_ref":row["paper_ref"],
                       "chunk_id":row["chunk_id"], "section":row.get("section_path","")[:120],
                       "page":row.get("page_number"),
                       "text":text if len(text)<=400 else text[:240]+"…[中略]…"+text[-150:]})
    return result


def check_request(messages, tools, maximum):
    """以 UTF-8 字节做保守估算，不声称是模型实际 token 数。"""
    size = len(json.dumps([messages, tools],ensure_ascii=False,separators=(",",":")).encode())
    if size + 4 * maximum + 4096 > 320000:
        raise ProviderError("context_budget")


def summary_parts(group):
    """正常小组保留整轮。单轮超长时显式标出角色和顺序，不截掉尾部。"""
    if sum(len(q)+len(a) for q,a in group) <= SUMMARY_PART:
        yield group
        return
    pending = []
    total = 0
    for turn, pair in enumerate(group, 1):
        length = sum(map(len, pair))
        if total + length > SUMMARY_PART and pending:
            yield pending
            pending, total = [], 0
        if length <= SUMMARY_PART:
            pending.append(pair)
            total += length
            continue
        for role, text in zip(("用户","助手"), pair):
            for pos in range(0,len(text),SUMMARY_PART):
                yield {"组内轮次":turn, "角色":role, "偏移":pos, "内容":text[pos:pos+SUMMARY_PART]}
    if pending:
        yield pending
