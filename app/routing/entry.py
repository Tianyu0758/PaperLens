"""接单前选择现有执行器。只决定队列，不能据此授权写稿、计算或读取文件。"""

import re

from app.presentation.requirements import intent


def complex_delivery(question: str) -> str | None:
    """只有显式分步查证并制作新稿时才增加规划请求，交付形式仍取自用户原话。"""
    request = intent(question)
    if request.mode == "make" and not re.match(r"^(?:请)?(?:继续|接着)", question.strip()) and re.search(
            r"先.{0,100}(?:查|检索|核对|阅读|分析|对比|比较|梳理|提取).{0,160}(?:再|然后|接着|最后)", question, re.S):
        return request.delivery or "outline"
    return None


def route_source(question: str) -> str | None:
    """进度仅读本地。带限定的接续或指代交给 Worker，独立的继续仍走原有规则。"""
    q = re.sub(r"\s+", "", question).strip("。!！?？")
    if re.fullmatch(r"(?:先(?:别|不要)继续[，,]?)?(?:请)?(?:告诉我|查看|查询)?(?:当前|现在|汇报|任务|当前任务|汇报任务)?"
                    r"(?:做到哪(?:里|儿|一步)了|进度|进度如何|进展如何)", q):
        return "rule"
    if complex_delivery(question) or re.match(r"^(?:请)?(?:接着|继续)[，,但先只把按]|^(?:把)?(?:刚才|上面|前面)(?:那个|的解释|说的|讲的)", q):
        return "model"
    return None


def execution_mode(question: str, requested: str) -> str:
    """分流只依赖原始请求，重复提交不受后来任务焦点变化的影响。"""
    if requested != "auto":
        return requested
    if route_source(question):
        return "agent"
    if re.fullmatch(r"(?:请\s*)?继续[。！! ]*", question.strip()):
        return "agent"
    if intent(question).mode != "other":
        return "agent"
    if re.search(r"第\s*[一二三四五六七八九十百0-9]+\s*页|源稿|上[一个]版|已有成果|"
                 r"\bpython\b|绘制|画图|计算.{0,20}(?:比例|差异|均值|标准差)", question, re.I):
        return "agent"
    return "qa"
