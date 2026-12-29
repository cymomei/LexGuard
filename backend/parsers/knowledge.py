"""文档顺序和标题路径在解析时确定，切片时不再猜测表头、页或标题。"""

import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from docx import Document
from docx.table import Table
from openpyxl import load_workbook
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from backend.agents.facts import normalize_pasted_text
from backend.parsers.contract_parser import _pdf_text

EXTENSIONS = {".pdf", ".docx", ".xlsx", ".pptx", ".txt", ".htm", ".html", ".md"}
MAX_UPLOAD = 32 * 1024**2


class InvalidDocument(ValueError):
    """可安全展示给上传者的错误。"""


@dataclass(frozen=True)
class Block:
    text: str
    context: str = ""
    fields: tuple[tuple[str, str], ...] = ()
    slide: int = 0


def _clean(text: str) -> str:
    return re.sub(
        r"[^\S\n]+", " ", text.replace("\r\n", "\n").replace("\r", "\n")
    ).strip()


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gb18030")


def _sections(lines):
    path = {}
    for level, text in lines:
        text = _clean(text)
        if not text:
            continue
        if level:
            path = {k: v for k, v in path.items() if k < level}
            path[level] = text
        else:
            yield Block(text, " / ".join(path.values()))


def _table(rows):
    for row in rows:
        values = [_clean(c.text) for c in row.cells]
        if any(values):
            yield " | ".join(values)


def _word(data):
    for item in Document(BytesIO(data)).iter_inner_content():
        if isinstance(item, Table):
            for row in _table(item.rows):
                yield 0, row
        else:
            match = re.fullmatch(
                r"(?:Heading|标题)\s*(\d+)", item.style.name, re.IGNORECASE
            )
            yield int(match[1]) if match else 0, item.text


def _excel(data):
    book = load_workbook(BytesIO(data), read_only=True, data_only=True)
    try:
        for sheet in book:
            headers = []
            for row in sheet.iter_rows(values_only=True):
                cells = [_clean(str(v)) if v is not None else "" for v in row]
                if not any(cells):
                    continue
                if not headers:
                    headers = cells
                    continue
                fields = tuple(
                    (headers[i] if i < len(headers) and headers[i] else f"列{i + 1}", v)
                    for i, v in enumerate(cells)
                    if v
                )
                prefix = f"[工作表: {sheet.title}]"
                yield Block(
                    prefix + " " + " | ".join(f"{k}: {v}" for k, v in fields),
                    prefix,
                    fields,
                )
    finally:
        book.close()


def _shapes(shapes, title_id):
    for shape in shapes:
        if shape.shape_id == title_id:
            continue
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _shapes(shape.shapes, title_id)
        elif shape.has_table:
            yield from _table(shape.table.rows)
        elif shape.has_text_frame:
            yield shape.text


def _slides(data):
    for number, slide in enumerate(Presentation(BytesIO(data)).slides, 1):
        title = slide.shapes.title
        context = _clean(title.text) if title is not None else ""
        lines = list(
            _shapes(slide.shapes, title.shape_id if title is not None else None)
        )
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame
            if notes and notes.text.strip():
                lines.append("备注：" + notes.text)
        text = "\n".join(filter(None, map(_clean, lines))) or context
        if text:
            yield Block(text, context or f"第{number}页", slide=number)


def _html(text):
    soup = BeautifulSoup(text, "html.parser")
    for tag in soup.select(
        "head, script, style, noscript, template, svg, iframe, [hidden]"
    ):
        tag.decompose()
    fragments = []

    def flush():
        if fragments:
            yield 0, "".join(fragments)
            fragments.clear()

    def walk(node):
        if isinstance(node, Comment):
            return
        if isinstance(node, NavigableString):
            fragments.append(str(node))
        elif isinstance(node, Tag):
            if re.fullmatch("h[1-6]", node.name):
                yield from flush()
                yield int(node.name[1]), node.get_text(" ", strip=True)
            elif node.name == "tr":
                yield from flush()
                cells = [
                    cell.get_text(" ", strip=True)
                    for cell in node.find_all(["td", "th"])
                ]
                if any(cells):
                    yield 0, " | ".join(cells)
            else:
                boundary = node.name in {
                    "div",
                    "p",
                    "br",
                    "section",
                    "article",
                    "li",
                    "pre",
                    "blockquote",
                    "table",
                }
                if boundary:
                    yield from flush()
                for child in node.children:
                    yield from walk(child)
                if boundary:
                    yield from flush()

    yield from walk(soup.body or soup)
    yield from flush()


def _markdown(text):
    fence = ""
    for line in text.splitlines():
        if match := re.match(r"^\s*(```|~~~)", line):
            fence = "" if fence == match[1] else fence or match[1]
        heading = not fence and re.match(r"^\s{0,3}(#{1,6})\s+(.+)", line)
        if heading:
            yield len(heading[1]), heading[2]
        else:
            yield 0, line


def _blocks(ext, data):
    if ext in {".docx", ".xlsx", ".pptx"}:
        with ZipFile(BytesIO(data)) as archive:
            if sum(info.file_size for info in archive.infolist()) > 128 * 1024**2:
                raise InvalidDocument("Office 文件解压后不能超过 128 MiB")
        if ext == ".docx":
            return _sections(_word(data))
        return _excel(data) if ext == ".xlsx" else _slides(data)
    if ext == ".pdf":
        if b"%PDF-" not in data[:1024]:
            raise InvalidDocument("PDF 文件头无效")
        text = normalize_pasted_text(_pdf_text(data))
    else:
        text = _decode(data)
        if "\x00" in text:
            raise InvalidDocument("请上传 UTF-8 或 GB18030 编码的文本")
    if ext in {".htm", ".html"}:
        return _sections(_html(text))
    if ext == ".md":
        return _sections(_markdown(text))
    return _sections((0, line) for line in text.splitlines())


def parse_blocks(filename: str, data: bytes) -> list[Block]:
    ext = Path(filename).suffix.lower()
    if ext not in EXTENSIONS:
        raise InvalidDocument(
            "仅支持 .pdf、.docx、.xlsx、.pptx、.txt、.html、.htm、.md"
        )
    if not data or len(data) > MAX_UPLOAD:
        raise InvalidDocument("文件不能为空且不能超过 32 MiB")
    try:
        blocks = list(_blocks(ext, data))
    except InvalidDocument:
        raise
    except Exception as exc:
        raise InvalidDocument(
            "无法解析文件，请核对文件格式、编码及密码保护状态"
        ) from exc
    if not blocks:
        raise InvalidDocument("未提取到有效正文或数据行，扫描件请先完成 OCR")
    return blocks
