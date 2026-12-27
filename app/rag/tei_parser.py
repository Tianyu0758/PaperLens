# 文件说明：从 Grobid 的 TEI XML 中提取论文元数据、摘要、章节、段落及图表说明等文字。
# 保留章节层级、直属图表及 back 中的叙述内容；参考文献与重复的资助元数据不混入正文。

from __future__ import annotations

import re
from dataclasses import dataclass, field

from lxml import etree


TEI_NS = {"tei": "http://www.tei-c.org/ns/1.0"}

# Grobid 偶尔将首页的图表转载许可与题名合并。只匹配开头的完整授权句，
# 不按第一个句点截断，避免误删多句标题、缩写或副标题。
_REPRODUCTION_NOTICE = re.compile(
    r"^(?:provided proper attribution is provided, )?[^.!?]{1,80} hereby grants permission "
    r"to reproduce (?:the )?(?:tables|figures|images)\b[^.!?]{0,240}\.(?: |$)",
    re.IGNORECASE,
)


@dataclass(slots=True)
class PaperMetadata:
    title: str | None
    authors: list[str]
    year: int | None
    doi: str | None


@dataclass(slots=True)
class ParsedSection:
    section_path: str
    section_type: str
    paragraphs: list[str] = field(default_factory=list)
    page_number: int | None = None


@dataclass(slots=True)
class ParsedPaper:
    metadata: PaperMetadata
    sections: list[ParsedSection]
    tei: bytes | None = None


SECTION_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("abstract",), "abstract"),
    (("introduction",), "introduction"),
    (("method", "approach", "methodology", "experimental setup", "data collection", "materials"), "methods"),
    (("result", "evaluation", "experiment", "finding"), "results"),
    (("discussion", "limitation"), "discussion"),
    (("conclusion", "future work"), "conclusion"),
    (("acknowledg",), "acknowledgements"),
    (("appendix", "appendices", "supplementary", "annex"), "appendix"),
    (("reference", "bibliography"), "references"),
)


def _text(element: etree._Element | None) -> str:
    if element is None:
        return ""
    return " ".join(part.strip() for part in element.itertext() if part.strip())


def classify_section(heading: str) -> str:
    normalized = heading.casefold()
    for keywords, section_type in SECTION_RULES:
        if any(keyword in normalized for keyword in keywords):
            return section_type
    return "other"


def _extract_year(root: etree._Element) -> int | None:
    date = root.find(".//tei:teiHeader//tei:publicationStmt//tei:date", TEI_NS)
    candidates = [] if date is None else [date.get("when", ""), _text(date)]
    for candidate in candidates:
        match = re.search(r"\b(19|20)\d{2}\b", candidate)
        if match:
            return int(match.group(0))
    return None


def _extract_authors(root: etree._Element) -> list[str]:
    authors: list[str] = []
    for author in root.xpath(".//tei:teiHeader//tei:sourceDesc//tei:author", namespaces=TEI_NS):
        name = _text(author.find(".//tei:persName", TEI_NS)) or _text(author)
        if name and name not in authors:
            authors.append(name)
    return authors


def _extract_title(root: etree._Element) -> str | None:
    """优先取题名声明，若只剩许可文字则尝试文章题名，排除期刊名。"""
    for path in (
        ".//tei:teiHeader//tei:titleStmt/tei:title",
        ".//tei:teiHeader//tei:analytic/tei:title",
        ".//tei:teiHeader//tei:title[@type='main']",
        ".//tei:teiHeader//tei:title",
    ):
        for element in root.iterfind(path, TEI_NS):
            if element.get("level") == "j":
                continue
            text = " ".join(_text(element).split())
            title = _REPRODUCTION_NOTICE.sub("", text, count=1)
            if title:
                return title
    return None


def _extract_metadata(root: etree._Element) -> PaperMetadata:
    doi = None
    for identifier in root.xpath(".//tei:teiHeader//tei:idno", namespaces=TEI_NS):
        if (identifier.get("type") or "").casefold() == "doi":
            doi = _text(identifier) or None
            break
    return PaperMetadata(
        title=_extract_title(root),
        authors=_extract_authors(root),
        year=_extract_year(root),
        doi=doi,
    )


def _caption_text(element: etree._Element) -> str:
    """仅取标题和图注，避免有表格时用整个元素回退而重复输出单元格。"""
    label = _text(element.find("./tei:head", TEI_NS))
    description = _text(element.find("./tei:figDesc", TEI_NS))
    if label and description.casefold().startswith(label.rstrip(" :").casefold()):
        return description
    return " ".join(part for part in (label, description) if part).strip()


def _attachment_content(element: etree._Element) -> list[str]:
    """保留图注、原始表格行和注释；不猜测混排单元格的正确阅读顺序或数值关系。"""
    local_name = etree.QName(element).localname
    is_table = local_name == "table" or element.get("type", "").casefold() == "table"
    kind = "TABLE" if is_table else local_name.upper()
    if local_name == "formula":
        value = _text(element)
        return [f"[FORMULA] {value}"] if value else []
    result: list[str] = []
    caption = _caption_text(element)
    if caption:
        result.append(f"[{kind}] {caption}")
    tables = [element] if local_name == "table" else element.findall("./tei:table", TEI_NS)
    for table in tables:
        for row in table.findall("./tei:row", TEI_NS):
            cells = [_text(cell) for cell in row.findall("./tei:cell", TEI_NS)]
            if any(cells):
                # Empty cells remain as separators; no column values are silently shifted.
                result.append("[TABLE_ROW] " + " | ".join(cells))
        # Some TEI tables contain free paragraphs instead of a row/cell grid.
        for paragraph in table.findall("./tei:p", TEI_NS):
            value = _text(paragraph)
            if value:
                result.append(f"[TABLE_TEXT] {value}")
    if local_name == "figure":
        for paragraph in element.findall("./tei:p", TEI_NS):
            value = _text(paragraph)
            if value:
                result.append(f"[{kind}_TEXT] {value}")
    for note in element.findall("./tei:note", TEI_NS):
        value = _text(note)
        if value:
            result.append(f"[{kind}_NOTE] {value}")
    return result


def _direct_content(div: etree._Element) -> list[str]:
    paragraphs: list[str] = []
    pending: list[str] = []
    for child in div:
        if not isinstance(child.tag, str):
            continue
        local_name = etree.QName(child).localname
        if local_name == "p":
            text = _text(child)
            if text:
                if pending:
                    text = f"{' '.join(pending)}\n{text}"
                    pending.clear()
                paragraphs.append(text)
        elif local_name in {"figure", "table", "formula"}:
            attachments = _attachment_content(child)
            if not attachments:
                continue
            tagged = "\n".join(attachments)
            if paragraphs:
                paragraphs[-1] = f"{paragraphs[-1]}\n{tagged}"
            else:
                pending.append(tagged)
    if pending:
        paragraphs.append("\n".join(pending))
    return paragraphs


def _walk_divs(
    div: etree._Element, parent_headings: list[str], output: list[ParsedSection],
    *, back_matter: bool = False, inherited_type: str | None = None,
) -> None:
    """提取章节树；back 中只保留叙述章节，排除书目和资助机构元数据。"""
    explicit_type = div.get("type", "").casefold()
    heading = _text(div.find("./tei:head", TEI_NS))
    if back_matter and (explicit_type in {"references", "bibliography", "bibl", "listbibl"}
                        or classify_section(heading) == "references"):
        return
    source_type = inherited_type
    if back_matter:
        if "acknowledg" in explicit_type:
            source_type = "acknowledgements"
            if not heading and not parent_headings:
                heading = "Acknowledgments"
        elif explicit_type in {"appendix", "appendices", "annex", "supplement", "supplementary"}:
            source_type = "appendix"
            if not heading and not parent_headings:
                heading = "Appendix"
    headings = parent_headings + ([heading] if heading else [])
    section_path = " > ".join(headings) or "Untitled"
    paragraphs = _direct_content(div)
    if paragraphs:
        output.append(
            ParsedSection(
                section_path=section_path,
                section_type=source_type or classify_section(heading or section_path),
                paragraphs=paragraphs,
            )
        )
    for child_div in div.findall("./tei:div", TEI_NS):
        _walk_divs(child_div, headings, output, back_matter=back_matter, inherited_type=source_type)


def _standalone_attachment(element: etree._Element) -> ParsedSection | None:
    """直属图表保存在独立章节，并通过章节类型和原 XML ID 标记来源。"""
    paragraphs = _attachment_content(element)
    if not paragraphs:
        return None
    name = etree.QName(element).localname
    kind = "table" if name == "table" or element.get("type", "").casefold() == "table" else name
    heading = _text(element.find("./tei:head", TEI_NS))
    identifier = element.get("{http://www.w3.org/XML/1998/namespace}id")
    label = heading or identifier or kind.title()
    if identifier and identifier != label:
        label = f"{label} ({identifier})"
    return ParsedSection(f"{kind.title()}s > {label}", kind, paragraphs)


def parse_tei(xml: bytes | str) -> ParsedPaper:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=False)
    try:
        root = etree.fromstring(xml.encode() if isinstance(xml, str) else xml, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"无效的 TEI XML: {exc}") from exc

    sections: list[ParsedSection] = []
    abstract = root.find(".//tei:teiHeader//tei:profileDesc//tei:abstract", TEI_NS)
    abstract_text = _text(abstract)
    if abstract_text:
        sections.append(ParsedSection("Abstract", "abstract", [abstract_text]))
    body = root.find("./tei:text/tei:body", TEI_NS)
    if body is not None:
        for child in body:
            if not isinstance(child.tag, str):
                continue
            name = etree.QName(child).localname
            if name == "div":
                _walk_divs(child, [], sections)
            elif name in {"figure", "table", "formula"}:
                attachment = _standalone_attachment(child)
                if attachment is not None:
                    sections.append(attachment)
            elif name == "p":
                value = _text(child)
                if value:
                    sections.append(ParsedSection("Untitled", "other", [value]))
    back = root.find("./tei:text/tei:back", TEI_NS)
    if back is not None:
        for div in back.findall("./tei:div", TEI_NS):
            _walk_divs(div, [], sections, back_matter=True)
    return ParsedPaper(metadata=_extract_metadata(root), sections=sections)
