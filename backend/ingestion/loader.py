"""以单条法规或案例为子块，保留章节、关联规则及可回溯的来源。"""

from datetime import date
from pathlib import Path
from typing import Self

from pydantic import ConfigDict, HttpUrl, ValidationError, model_validator

from backend.schemas.protocol import LegalCitation, ValidityStatus

SEED_PATH = Path(__file__).resolve().parents[2] / "data" / "seed_legal_knowledge.jsonl"
VARCHAR_LIMITS = {
    "chunk_id": 64,
    "doc_type": 32,
    "title": 256,
    "article_no": 64,
    "category": 64,
    "validity_status": 32,
    "law_level": 64,
    "effective_date": 32,
    "content": 4096,
    "parent_context": 8192,
}


class KnowledgeChunk(LegalCitation):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    category: str
    law_level: str
    effective_date: str
    validity_status: ValidityStatus
    source_url: HttpUrl | None = None

    @model_validator(mode="after")
    def validate_chunk(self) -> Self:
        if date.fromisoformat(self.effective_date).isoformat() != self.effective_date:
            raise ValueError("施行或发布日期应为 YYYY-MM-DD")
        if not self.parent_context:
            self.parent_context = f"{self.category} / {self.title} / {self.article_no}"
        if self.source_url and str(self.source_url) not in self.parent_context:
            self.parent_context += f"\n来源：{self.source_url}"
        for field, limit in VARCHAR_LIMITS.items():
            value = getattr(self, field)
            if not value or len(value.encode("utf-8")) > limit:
                raise ValueError(f"{field} 不能为空且不能超过 {limit} 字节")
        return self

    def record(self) -> dict[str, str]:
        return self.model_dump(include=set(VARCHAR_LIMITS))


def load_jsonl(path: str | Path = SEED_PATH) -> list[KnowledgeChunk]:
    """整份校验完成后才允许写入，避免坏行导致部分导入。"""
    rows = []
    seen = set()
    with Path(path).open(encoding="utf-8-sig") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                chunk = KnowledgeChunk.model_validate_json(line)
            except ValidationError as exc:
                raise ValueError(f"{path} 第 {number} 行无效：{exc}") from exc
            if chunk.chunk_id in seen:
                raise ValueError(
                    f"{path} 第 {number} 行 chunk_id 重复：{chunk.chunk_id}"
                )
            seen.add(chunk.chunk_id)
            rows.append(chunk)
    if not rows:
        raise ValueError(f"{path} 没有可入库的记录")
    return rows
