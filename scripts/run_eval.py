"""使用本地语料及 MOCK 服务评测检索与咨询图。"""

import argparse
import asyncio
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from langgraph.types import Command

from backend.agents.consult_graph import build_consult_graph
from backend.core.clients import StorageClients
from backend.core.config import Settings
from backend.retrieval.service import RetrievalService

DATA = ROOT / "data"
DEFAULT_CORPUS = DATA / "corpus/legal_knowledge.jsonl"
SMOKE = DATA / "eval/retrieval_smoke.json"


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str | None = None
    kind: Literal["retrieval", "qa", "clarify", "obsolete", "calculate"] = "retrieval"
    query: str = Field(min_length=1)
    expected: str | None = Field(default=None, min_length=1)
    missing_slots: list[str] = Field(default_factory=list)
    resume: dict[str, Any] | None = None
    obsolete_id: str | None = None
    tool: str | None = None
    amounts: dict[str, Decimal] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.kind in ("retrieval", "qa", "obsolete") and not self.expected:
            raise ValueError("缺少目标引文 expected")
        if self.kind == "obsolete" and not self.obsolete_id:
            raise ValueError("旧法题缺少对照 ID")
        if self.kind == "clarify" and not self.missing_slots:
            raise ValueError("追问题缺少预期槽位")
        if (self.kind == "calculate" or self.tool or self.amounts) and (
            not self.tool or not self.amounts
        ):
            raise ValueError("金额题需要 tool 和 amounts")
        return self


def load_dataset(path: Path, limit: int | None = None) -> list[Question]:
    if limit is not None and limit < 1:
        raise ValueError("--limit 必须为正整数")
    items = TypeAdapter(list[Question]).validate_json(
        path.read_bytes().decode("utf-8-sig")
    )
    if not items:
        raise ValueError("数据集不能为空")
    return items[:limit]


class Result(BaseModel):
    question: Question
    elapsed_ms: float = 0
    ids: list[str] = Field(default_factory=list)
    before: list[str] = Field(default_factory=list)
    rank: int | None = None
    interrupted: bool = False
    slots: list[str] = Field(default_factory=list)
    blocked: bool = False
    amount_ok: bool = False
    passed: bool = False
    details: str = ""
    error: str = ""


async def run_one(
    service: RetrievalService, graph, question: Question, index: int
) -> Result:
    q = question
    r = Result(question=q)
    start = perf_counter()
    try:
        if q.kind == "retrieval":
            cites = await service.search(q.query)
            complete = True
        else:
            if q.kind == "obsolete":
                candidates = await service.search(q.query, only_effective=False)
                r.before = [
                    c.chunk_id for c in candidates if c.validity_status == "已废止"
                ]
            config = {
                "configurable": {"thread_id": f"eval-{index}"},
                "recursion_limit": 15,
            }
            state = await graph.ainvoke({"message": q.query}, config)
            pending = state.get("__interrupt__", [])
            r.interrupted = bool(pending)
            if pending:
                r.slots = pending[0].value["missing_slots"]
                r.details = "追问 " + "、".join(r.slots)
                if q.resume:
                    state = await graph.ainvoke(Command(resume=q.resume), config)
            cites = state.get("citations", [])
            complete = bool(state.get("final_answer")) and not state.get(
                "__interrupt__"
            )
            if q.tool:
                results = state.get("tool_results", [])
                tool = results[0] if len(results) == 1 else {}
                r.amount_ok = (
                    complete
                    and tool.get("tool") == q.tool
                    and not tool.get("estimate", False)
                    and all(
                        k in tool and Decimal(str(tool[k])) == v
                        for k, v in q.amounts.items()
                    )
                )
                r.details += (
                    " "
                    + str(tool.get("tool", "未调用工具"))
                    + " "
                    + " ".join(f"{k}={tool.get(k, '—')}" for k in q.amounts)
                )
        r.ids = [c.chunk_id for c in cites[:5]]
        if q.expected in r.ids:
            r.rank = r.ids.index(q.expected) + 1
        effective = bool(cites) and all(c.validity_status == "现行有效" for c in cites)
        if q.kind == "obsolete":
            r.blocked = bool(
                q.obsolete_id in r.before
                and effective
                and r.rank
                and complete
                and not r.interrupted
            )
            r.details = "过滤前旧法 " + ("、".join(r.before) or "未命中对照")
        if q.kind == "clarify":
            r.passed = (
                r.interrupted
                and set(q.missing_slots) == set(r.slots)
                and (not q.resume or complete)
            )
        else:
            r.passed = complete and not r.interrupted and effective
        if q.expected:
            r.passed = r.passed and bool(r.rank)
        if q.tool:
            r.passed = r.passed and r.amount_ok
        if q.kind == "obsolete":
            r.passed = r.passed and r.blocked
    except (ValueError, OSError, RuntimeError, ArithmeticError, LookupError) as exc:
        r.error = f"{type(exc).__name__} {exc}"[:180]
        r.passed = False
    r.elapsed_ms = (perf_counter() - start) * 1000
    return r


async def evaluate(
    questions: list[Question], corpus: Path = DEFAULT_CORPUS
) -> list[Result]:
    settings = Settings(mock_external_services=True, mock_corpus_path=corpus)
    storage = StorageClients(settings)
    try:
        service = RetrievalService(storage)
        graph = build_consult_graph(settings=settings, search=service.search)
        return [await run_one(service, graph, q, i) for i, q in enumerate(questions)]
    finally:
        await storage.close()


def ratio(flags: list[bool]) -> str:
    if not flags:
        return "不适用（0 题）"
    return f"{sum(flags) / len(flags):.1%}（{sum(flags)}/{len(flags)}）"


def cell(text: str) -> str:
    return " ".join(text.splitlines()).replace("|", r"\|")


def report(results: list[Result], dataset: Path, corpus: Path) -> str:
    ranked = [r for r in results if r.question.expected]
    mrr = sum(1 / r.rank for r in ranked if r.rank) / len(ranked) if ranked else None
    spent = sum(r.elapsed_ms for r in results)
    types = Counter(r.question.kind for r in results)
    metrics = {
        "Hit@5": ratio([bool(r.rank) for r in ranked]),
        "MRR@5": f"{mrr:.4f}" if mrr is not None else "不适用（0 题）",
        "追问触发率": ratio(
            [r.interrupted for r in results if r.question.kind == "clarify"]
        ),
        "非追问题误触发率": ratio(
            [
                r.interrupted
                for r in results
                if r.question.kind not in ("clarify", "retrieval")
            ]
        ),
        "旧法拦截率": ratio(
            [r.blocked for r in results if r.question.kind == "obsolete"]
        ),
        "工具与金额一致率": ratio([r.amount_ok for r in results if r.question.tool]),
        "样例通过率": ratio([r.passed for r in results]),
        "累计耗时": f"{spent:.1f} ms",
        "平均耗时": f"{spent / len(results):.1f} ms",
    }
    lines = [
        "# LexGuard 离线评测",
        "",
        f"MOCK · {dataset.name} · {corpus.name} · {len(results)} 题",
        "",
        " / ".join(f"{k} × {v}" for k, v in types.items()),
        "",
        "使用本地 BM25 和模拟精排。排名只计有目标 ID 的题，前五未命中计零。旧法题须先召回指定废止记录，过滤后命中目标且全部引文现行。耗时包含首次建索引和对照查询。",
        "",
        "| 指标 | 结果 |",
        "| --- | ---: |",
        *[f"| {k} | {v} |" for k, v in metrics.items()],
        "",
        "## 逐题结果",
        "",
        "| 编号 | 问题 | 通过 | 排名 | 耗时 ms | 目标与观测 | 前五 ID |",
        "|---|---|---|---:|---:|---|---|",
    ]
    for i, r in enumerate(results, 1):
        q = r.question
        info = (q.expected or "") + " " + (r.error or r.details)
        lines.append(
            f"| {cell(q.id or str(i))} | {cell(q.query)} | {'是' if r.passed else '否'} | {r.rank or '—'} | {r.elapsed_ms:.1f} | {cell(info)} | {', '.join(r.ids)} |"
        )
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=SMOKE)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        questions = load_dataset(args.dataset, args.limit)
        if not args.corpus.is_file():
            raise ValueError("语料文件不存在")
        output = args.output or ROOT / "reports" / f"{args.dataset.stem}.md"
        if (
            output.suffix.lower() != ".md"
            or (DATA / "corpus").resolve() in output.resolve().parents
        ):
            raise ValueError("请指定语料目录之外的 Markdown 报告路径")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    rows = asyncio.run(evaluate(questions, args.corpus))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(report(rows, args.dataset, args.corpus), encoding="utf-8")
    print(f"{sum(r.passed for r in rows)}/{len(rows)} 题通过 · {output}")
    if any(r.error for r in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
