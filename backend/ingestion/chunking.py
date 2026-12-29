"""以文档边界为单位切片，同时满足字符预算和 Milvus 的 UTF-8 字节预算。"""

import re
from collections.abc import Iterator
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from backend.ingestion.loader import VARCHAR_LIMITS
from backend.parsers.contract_parser import ARTICLE
from backend.parsers.knowledge import Block
from backend.schemas.protocol import LegalCitation, ValidityStatus

SECTION = re.compile(r"^第[〇零一二三四五六七八九十百千万两\d]+([编章节])")
POINT = re.compile(
    r"^[【〔\[]?(指导案例\s*\d+\s*号|裁判要点|裁判理由|基本案情|裁判结果|关联法条|关键词)[】〕\]]?"
)
ITEM = re.compile(r"^([（(]?[一二三四五六七八九十\d]+[、.．）)])")


class Options(BaseModel):
    title: str
    doc_type: Literal["statute", "guiding_case"] = "statute"
    validity_status: ValidityStatus = "现行有效"
    effective_date: date | None = None
    chunk_strategy: Literal["auto", "legal_article", "sliding_window"] = "auto"
    chunk_size: int = Field(default=800, ge=1, le=16384)
    chunk_overlap: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def check_overlap(self):
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("重叠字数必须小于切片大小")
        return self


def _clip(text: str, size: int) -> str:
    return text[:size].encode()[:size].decode(errors="ignore")


def _windows(text: str, size: int, overlap: int, budget: int) -> Iterator[str]:
    offset = 0
    while offset < len(text):
        part = _clip(text[offset : offset + size], budget)
        if not part:
            raise ValueError("切片长度不足")
        if offset + len(part) >= len(text):
            if part.strip():
                yield part.strip()
            return
        # 优先在段、款及句尾断开，保证有足够的新内容，避免高重叠率导致停滞。
        floor = max(len(part) // 2, min(overlap + 1, len(part)))
        for marks in ("\n", "。！？；"):
            end = max(part.rfind(mark, floor - 1) for mark in marks)
            if end >= 0:
                part = part[: end + 1]
                break
        if part.strip():
            yield part.strip()
        offset += len(part) - min(overlap, len(part) - 1)


def _row(block: Block, opts: Options, limit: int):
    prefix = block.context + " "
    pending = ""
    for key, value in block.fields:
        label = _clip(key, max(1, (limit - len(prefix.encode())) // 2)) + ": "
        available = limit - len((prefix + label).encode())
        # 仅在同一单元格的续片间重叠，不能将上一行的数据带到下一行。
        width = max(1, opts.chunk_size - len(prefix + label))
        for part in _windows(
            value, width, min(opts.chunk_overlap, width - 1), available
        ):
            field = label + part
            candidate = pending + " | " + field if pending else prefix + field
            if pending and (
                len(candidate) > opts.chunk_size or len(candidate.encode()) > limit
            ):
                yield pending
                pending = prefix + field
            else:
                pending = candidate
    if pending:
        yield pending


def _units(blocks: list[Block], legal: bool):
    """在同一标题下聚合段落。工作表行和幻灯片始终独立。"""
    path = {}
    source = context = article = case = ""
    lines = []
    for block in blocks:
        if block.fields or block.slide or source != block.context:
            if lines:
                yield Block("\n".join(lines), context), article
                lines = []
            path.clear()
            case = article = ""
            source = context = block.context
            if legal:
                for title in source.split(" / "):
                    if match := ARTICLE.match(title) or POINT.match(title):
                        article = match[1]
        if block.fields or block.slide:
            yield block, f"第{block.slide}页" if block.slide else ""
            continue
        for line in block.text.splitlines():
            line = line.strip()
            if not line:
                continue
            section = legal and SECTION.match(line)
            number = legal and (ARTICLE.match(line) or POINT.match(line))
            if legal and article.startswith("裁判要点") and (item := ITEM.match(line)):
                number = item
            if (section or number) and lines:
                yield Block("\n".join(lines), context), article
                lines = []
            if section:
                level = "编章节".index(section[1])
                path = {k: v for k, v in path.items() if k < level}
                path[level] = line
                article = ""
                continue
            if number:
                article = number[1]
                if article.startswith("指导案例"):
                    case = article
                if number.re == ITEM:
                    article = "裁判要点" + article
            context = " / ".join(filter(None, [block.context, *path.values(), case]))
            lines.append(line)
    if lines:
        yield Block("\n".join(lines), context), article


def chunk_blocks(
    doc_id: str,
    blocks: list[Block],
    opts: Options,
    limits: dict[str, int] = VARCHAR_LIMITS,
) -> tuple[str, list[LegalCitation]]:
    strategy = opts.chunk_strategy
    if strategy == "auto":
        structured = any(
            not (b.fields or b.slide)
            and any(
                ARTICLE.match(t) or POINT.match(t)
                for t in [b.text, *b.context.split(" / ")]
            )
            for b in blocks
        )
        strategy = "legal_article" if structured else "sliding_window"
    rows = []
    for unit, article in _units(blocks, strategy == "legal_article"):
        parts = (
            _row(unit, opts, limits["content"])
            if unit.fields
            else _windows(
                unit.text, opts.chunk_size, opts.chunk_overlap, limits["content"]
            )
        )
        for content in parts:
            seq = len(rows) + 1
            key = f"kb_{doc_id}_{seq:06d}"
            if len(key) > limits["chunk_id"] or seq > 50000:
                raise ValueError("切片数量超出限制")
            rows.append(
                LegalCitation(
                    chunk_id=key,
                    doc_type=opts.doc_type,
                    title=_clip(opts.title, limits["title"]),
                    article_no=_clip(article or f"第{seq}片", limits["article_no"]),
                    content=content,
                    parent_context=_clip(
                        unit.context or opts.title, limits["parent_context"]
                    ),
                    validity_status=opts.validity_status,
                    effective_date=opts.effective_date.isoformat()
                    if opts.effective_date
                    else "",
                )
            )
    if not rows:
        raise ValueError("未识别到可切片的正文")
    return strategy, rows
