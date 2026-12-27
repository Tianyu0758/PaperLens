"""4D-2 的固定材料与模型回复。只模拟 HTTP 返回，检索编号和源稿版本均从当前任务获取。"""

import json
import re
from hashlib import sha256
from io import BytesIO
from pathlib import Path

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from tests.agent_fixtures import tool


PAPER = (Path(__file__).resolve().parents[2] / "QASPER_从零测试" / "原始材料_20篇"
         / "pdfs" / "1912.01214v1.pdf")
PAPER_HASH = "051937e825db1c32aa51acdbbcaa5fa52df5557bb0aff04b75027694dc62786c"
CASES = {
    "Q1": ("请用一句中文说明这篇论文用了哪些实验数据集，并在结论后标明来源。",),
    "Q2": ("新方法比基线提升了多少个百分点？差异显著吗？请给出具体 p 值和出处。",),
    "H1": ("给组会准备四页汇报，按研究问题、方法、结果、局限来讲。", "可以", "只把第 2 页标题改成实验设计"),
}


def paper_pdf(path):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != PAPER_HASH:
        raise ValueError("Q1 PDF 与固定的 1912.01214v1 材料不一致，请检查版本。")
    return raw


def synthetic_pdf():
    """测试材料 A 不提供显著性检验结果，避免把评分要求或推导答案写入正文。"""
    lines = [
        "Study A: Text classification",
        "Does adding word frequency improve text classification accuracy?",
        "We compared the baseline classifier with the same classifier",
        "augmented with word frequency features on a fixed T1 test split.",
        "Both methods were evaluated on the same 100 examples.",
        "Accuracy is the fraction of correctly classified examples.",
        "Baseline accuracy was 80%. With word frequency it was 85%.",
        "We only evaluated on T1.",
    ]
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=820)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    stream = DecodedStreamObject()
    text = " ".join(f"({line}) Tj T*" for line in lines)
    stream.set_data(f"BT /F1 13 Tf 18 TL 40 750 Td {text} ET".encode("ascii"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    buf = BytesIO()
    writer.write(buf)
    return buf.getvalue()


def plan(payload):
    sources = json.loads(payload["messages"][1]["content"].split("\n可引用证据\n")[-1])
    evidence = next(row["evidence_id"] for row in sources if "85%" in row["text"])
    slides = [
        ("question", "研究问题", "加入词频特征能否提升文本分类准确率？"),
        ("method", "研究方法", "固定 T1 测试集的 100 个样本，对比基础分类器与加入词频的分类器。"),
        ("results", "实验结果", "准确率从 80% 提高到 85%，增加 5 个百分点。"),
        ("limits", "研究局限", "只在 T1 上验证，尚不能推断其他测试集上的表现。"),
    ]
    return {"title": "词频特征与文本分类", "slides": [
        {"slide_id": sid, "template": "bullets", "title": title, "bullets": [body],
         "evidence_ids": [evidence]} for sid, title, body in slides]}


def reply(case, turn, payload):
    """顺序固定。问答从本轮检索中选出处。首稿走规划子助手，定点改标题走原有版本管理。"""
    if payload.get("response_format"):
        return {"content": json.dumps(plan(payload), ensure_ascii=False)}
    messages = payload["messages"]
    names = {c["id"]: c["function"]["name"] for m in messages for c in m.get("tool_calls", [])}
    results = {names[m["tool_call_id"]]: json.loads(m["content"])
               for m in messages if m["role"] == "tool"}
    if any(not r.get("ok", True) for r in results.values()):
        raise ValueError("模拟流程中工具返回失败")
    tools = {t["function"]["name"] for t in payload["tools"]}
    if case != "H1" or "list_artifacts" not in tools:
        if "search_paper" not in results:
            question = ("Europarl MultiUN public datasets" if case == "Q1"
                        else "word frequency baseline accuracy T1")
            return tool("search_paper", question=question, top_k=5)
        hits = results["search_paper"]["results"]
        if case == "Q1":
            hit = next(h for h in hits if re.search(r"Europarl.{0,140}Multi[- ]?UN", h["text"], re.I | re.S))
            return {"content": f"论文使用了 Europarl 和 MultiUN 两个实验数据集 [{hit['number']}]。"}
        hit = next(h for h in hits if "80%" in h["text"] and "85%" in h["text"])
        if case == "Q2":
            return {"content": f"准确率从 80% 提高到 85%，提升了 5 个百分点 [{hit['number']}]。"
                               "材料没有报告显著性检验，无法判断差异是否显著，也无法给出具体 p 值。"}
        return {"content": "按研究问题、方法、实验结果、研究局限设计四页。"}
    if "list_artifacts" not in results:
        return tool("list_artifacts")
    if "plan_presentation" not in results:
        args = {"objective": CASES[case][turn-1]}
        if turn == 3:
            args["source_artifact_id"] = next(f["artifact_id"] for f in results["list_artifacts"]["files"]
                                              if f["kind"] == "plan" and f["revision"] == 1)
        return tool("plan_presentation", **args)
    if turn == 1:
        return {"content": "四页大纲已生成，等待确认。"}
    if "render_presentation" not in results:
        return tool("render_presentation", plan_artifact_id=results["plan_presentation"]["plan_artifact_id"])
    if "preview_presentation" not in results:
        return tool("preview_presentation", html_artifact_id=results["render_presentation"]["html_artifact_id"])
    return {"content": "已更新第二页标题。"}
