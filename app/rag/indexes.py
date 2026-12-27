"""PostgreSQL 建立倒排记录与检索时共用的分词规则。"""
# 定义分词规则
import re


def terms(text: str):
    """保留学术缩写、数值和英文单词，中文连续片段按双字切词。"""
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+(?:[-_.][a-z0-9]+)*", text.casefold()):
        if "\u3400" <= word[0] <= "\u9fff" and len(word) > 1:
            yield from (word[i:i+2] for i in range(len(word)-1))
        else:
            yield word
