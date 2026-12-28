"""共享协议。流式接口逐条返回 SSETraceEvent，最终结果可用于 done 事件和会话归档。"""

from typing import Annotated, Any, Literal

from fastapi import UploadFile
from pydantic import (
    BaseModel,
    Field,
    StringConstraints,
    computed_field,
    field_validator,
)

ValidityStatus = Literal["现行有效", "已修改", "已废止"]


class LegalCitation(BaseModel):
    """检索与精排后的法条或指导案例。"""

    chunk_id: str
    doc_type: Literal["statute", "guiding_case"]
    title: str
    article_no: str
    content: str
    parent_context: str = ""
    validity_status: ValidityStatus = "现行有效"
    effective_date: str = ""
    rerank_score: float = 0.0


class CaseProfile(BaseModel):
    """跨轮次保留的案情事实与待补充要素。"""

    dispute_category: str = ""
    user_role: str = ""
    confirmed_facts: list[str] = Field(default_factory=list)
    key_numbers: dict[str, Any] = Field(default_factory=dict)
    missing_critical_slots: list[str] = Field(default_factory=list)


class ClauseRiskItem(BaseModel):
    """单条合同批注及其引文核验状态。"""

    clause_id: str
    clause_title: str
    original_text: str
    risk_level: Literal["high", "medium", "low", "pass"]
    stance_impact: str
    citations: list[LegalCitation] = Field(default_factory=list)
    suggested_revision: str = ""
    citation_verified: bool = False


class SSETraceEvent(BaseModel):
    event_type: Literal[
        "node_start",
        "node_end",
        "hitl_interrupt",
        "answer_token",
        "citations",
        "clause_risk",
        "done",
        "error",
    ]
    node_name: str = ""
    duration_ms: int | None = Field(default=None, ge=0)
    payload: dict[str, Any] = Field(default_factory=dict)

    def to_sse(self) -> str:
        """每帧包含完整事件 JSON，文本中的换行由 JSON 编码转义。"""
        return f"event: {self.event_type}\ndata: {self.model_dump_json()}\n\n"


NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ConsultRequest(BaseModel):
    thread_id: NonBlank
    message: NonBlank


class ConsultResumeRequest(BaseModel):
    thread_id: NonBlank
    resume_value: Any


class ConsultResponse(BaseModel):
    thread_id: NonBlank
    final_answer: str
    case_profile: CaseProfile = Field(default_factory=CaseProfile)
    citations: list[LegalCitation] = Field(default_factory=list)


class ContractUploadRequest(BaseModel):
    """multipart/form-data 中的 file 字段。"""

    file: UploadFile

    @field_validator("file")
    @classmethod
    def check_extension(cls, file: UploadFile) -> UploadFile:
        if not (file.filename or "").lower().endswith((".docx", ".pdf")):
            raise ValueError("请上传 .docx 或 .pdf 合同文件")
        return file


class ContractUploadResponse(BaseModel):
    """主体识别完成后，前端用 thread_id 和所选立场恢复审查。"""

    thread_id: NonBlank
    task_id: NonBlank
    contract_type: str
    party_a_name: str
    party_b_name: str
    minio_url: str = ""


class ContractReviewRequest(BaseModel):
    thread_id: NonBlank
    stance: Literal["party_a", "party_b"]


class ContractReviewResponse(BaseModel):
    thread_id: NonBlank
    task_id: NonBlank
    stance: Literal["party_a", "party_b", "neutral"]
    total_clauses: int = Field(ge=0)
    risk_items: list[ClauseRiskItem] = Field(default_factory=list)
    summary_markdown: str = ""

    @computed_field
    @property
    def risk_counts(self) -> dict[str, int]:
        counts = {"high": 0, "medium": 0, "low": 0, "pass": 0}
        for item in self.risk_items:
            counts[item.risk_level] += 1
        return counts


class SessionResponse(BaseModel):
    thread_id: NonBlank
    mode: Literal["consult", "contract"]
    messages: list[dict[str, Any]] = Field(default_factory=list)
    case_profile: CaseProfile | None = None
    contract_report: ContractReviewResponse | None = None


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    mock_external_services: bool
    services: dict[str, Literal["ok", "mock", "error"]]
    error_details: dict[str, str] | None = None
