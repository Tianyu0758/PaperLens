"""统一入口的自动分流、旧接口兼容和插问接续。"""
import pytest
from app.chat.chat_schema import Question
from app.presentation.requirements import intent
from tests.test_task_foundation import OWNER, store


@pytest.mark.parametrize("text,mode", [
    ("Encoder 是什么", "qa"), ("继续讲 Encoder", "qa"),
    ("帮我做一份组会汇报", "agent"), ("继续", "agent"), ("可以，继续", "agent"),
    ("请用 Python 计算两组数据的差异", "agent"),
    ("把第 2 页标题改成研究问题", "agent"),
    ("只解释第 3 页，不要修改", "agent"),
    ("按这版大纲生成 HTML", "agent"), ("你能做 HTML 汇报吗？", "agent"),
])
def test_auto_dispatch(store, text, mode):
    data = Question(question=text, request_id="r", model_config_id="c", model_config_revision=1, context_epoch=1)
    assert store.prepare(OWNER,"s",data,None)[2] == mode
    for forced in ("qa","agent"):
        assert store.prepare(OWNER,"s",data.model_copy(update={"mode":forced}),None)[2] == forced


@pytest.mark.parametrize("question,expected", [
    ("能帮我把这篇论文做成一份组会汇报吗？", "make"),
    ("可以帮我做一份汇报吗？", "make"),
    ("你能做 HTML 汇报吗？", "consult"),
    ("先不要做汇报，解释一下 Encoder", "other"),
    ("只解释第 3 页，不要修改", "other"),
    ("能帮我解释怎么做一份汇报吗？", "other"),
    ("先别继续，告诉我做到哪儿了", "other"),
])
def test_request_is_distinct_from_question_or_negation(question, expected):
    assert intent(question).mode == expected
