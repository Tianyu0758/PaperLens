"""检查 Grobid 将页首许可并入标题的情况，保护多句标题和原文。"""

import pytest

from app.rag.tei_parser import parse_tei


NOTICE = (
    "Provided proper attribution is provided, Google hereby grants permission to "
    "reproduce the tables and figures in this paper solely for use in journalistic or scholarly works."
)


def paper(title, alternate=""):
    return parse_tei(f"""<TEI xmlns="http://www.tei-c.org/ns/1.0">
        <teiHeader><fileDesc>
          <titleStmt><title type="main">{title}</title></titleStmt>
          <sourceDesc><biblStruct><analytic><title type="main">{alternate}</title></analytic></biblStruct></sourceDesc>
        </fileDesc></teiHeader>
        <text><body><p>{NOTICE}</p></body></text>
    </TEI>""")


def test_notice_in_both_grobid_titles():
    title = NOTICE + " Attention Is All You Need"
    parsed = paper(title, title)
    assert parsed.metadata.title == "Attention Is All You Need"
    assert parsed.sections[0].paragraphs == [NOTICE]


def test_multiline_notice_preserves_full_title():
    title = "What Next? A Study of U.S. Patents. Part II"
    prefix = NOTICE.replace("Google", "Example Lab").replace("tables and figures", "tables\n  and figures")
    assert paper(prefix + "\n<hi>" + title + "</hi>").metadata.title == title


@pytest.mark.parametrize("title", [
    "Attention Is All You Need",
    "One Step. Two Steps. A Study of Model Scaling",
    "Permission to Reproduce Figures in Scholarly Works. A Survey",
    "Author Guidelines. " + NOTICE,
    "论文中的图表如何引用？一项实证研究。",
])
def test_keep_ordinary_titles(title):
    assert paper(title).metadata.title == title


def test_notice_without_title_uses_article_title_if_available():
    assert paper(NOTICE, "A Separate Article Title").metadata.title == "A Separate Article Title"
    assert paper(NOTICE).metadata.title is None


def test_journal_cannot_replace_missing_article_title():
    xml = f"""<TEI xmlns="http://www.tei-c.org/ns/1.0"><teiHeader><fileDesc>
        <titleStmt><title>{NOTICE}</title></titleStmt>
        <sourceDesc><biblStruct><monogr><title level="j">Example Journal</title>
        </monogr></biblStruct></sourceDesc></fileDesc></teiHeader></TEI>"""
    assert parse_tei(xml).metadata.title is None
