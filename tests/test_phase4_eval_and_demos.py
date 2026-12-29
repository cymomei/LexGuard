import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from backend.api.main import create_app
from backend.core.config import Settings
from backend.ingestion.loader import SEED_PATH, load_jsonl
from backend.parsers.contract_parser import parse_contract
from scripts.generate_demo_contracts import OUTPUT, generate
from scripts.run_eval import (
    DATA,
    DEFAULT_CORPUS,
    SMOKE,
    Question,
    Result,
    evaluate,
    load_dataset,
    report,
)

SAMPLE = DATA / "corpus/sample_200.jsonl"
EXTENDED = DATA / "eval/end_to_end_sample.json"


def test_corpus_shapes_and_sample():
    seed, small, full = (
        [x for x in load_jsonl(path)] for path in (SEED_PATH, SAMPLE, DEFAULT_CORPUS)
    )
    assert (len(seed), len(small), len(full)) == (24, 200, 3711)
    full_by_id = {x.chunk_id: x for x in full}
    assert all(full_by_id[x.chunk_id] == x for x in small)
    assert {x.chunk_id for x in seed} <= {x.chunk_id for x in small}
    assert all(x.source_url and str(x.source_url) in x.parent_context for x in full)


def test_procedure_laws_match_sources_and_corpus():
    from scripts.build_procedure import LAWS, article_no, chunks

    delta = load_jsonl(DATA / "corpus/procedure_402.jsonl")
    full = {row.chunk_id: row for row in load_jsonl(DEFAULT_CORPUS)}
    assert len(delta) == 402
    assert all(full[row.chunk_id] == row for row in delta)
    sources = json.loads((DATA / "audit/procedure_sources.json").read_text("utf8"))
    for stem, (name, _, date, count) in LAWS.items():
        text = (DATA / f"sources/{stem}.txt").read_text("utf8")
        url = sources[stem]["sources"][0]["url"]
        rows = [r for r in delta if r.title == f"《中华人民共和国{name}》"]
        assert [r.article_no for r in rows] == [article_no(i + 1) for i in range(count)]
        for row, source in zip(rows, chunks(stem, text, url), strict=True):
            assert row.content == source["content"]
            assert row.parent_context == source["parent_context"] + f"\n来源：{url}"
            assert row.effective_date == date and row.validity_status == "现行有效"
    assert "（四）" in full["statute_civil_procedure_0122"].content
    assert "（三）选定的仲裁机构。" in full["statute_arbitration_0027"].content


def test_dataset_constraints(tmp_path: Path):
    assert len(load_dataset(SMOKE, 2)) == 2
    with pytest.raises(ValueError):
        load_dataset(SMOKE, 0)
    broken = tmp_path / "invalid.json"
    broken.write_text(
        '[{"query":"test","kind":"obsolete","expected":"id"}]', encoding="utf8"
    )
    with pytest.raises(ValidationError):
        load_dataset(broken)


@pytest.mark.asyncio
async def test_retrieval_corpus_cache_isolation_and_report():
    qs = load_dataset(SMOKE)
    assert len(qs) == 10
    case = next(q for q in qs if q.expected == "case_guiding_237")
    assert not (await evaluate([case], SEED_PATH))[0].passed
    assert (await evaluate([case], SAMPLE))[0].passed
    found = await evaluate(qs)
    assert all(r.rank and r.passed for r in found)
    assert not (await evaluate([case], SEED_PATH))[0].passed
    md = report(found, SMOKE, DEFAULT_CORPUS)
    assert "Hit@5" in md and "10/10" in md and "不适用" in md


@pytest.mark.asyncio
async def test_graph_questions_and_control_group():
    rows = await evaluate(load_dataset(EXTENDED))
    assert all(r.passed for r in rows), [
        (r.question.id, r.details, r.error) for r in rows if not r.passed
    ]
    assert any(r.amount_ok and r.interrupted for r in rows)
    controls = [r for r in rows if r.question.kind == "obsolete"]
    assert len(controls) == 2
    for r in controls:
        assert (
            r.question.obsolete_id in r.before and r.question.obsolete_id not in r.ids
        )
    # 无对照命中不能当作拦截成功，即使过滤后有目标法条。
    invalid = controls[0].question.model_copy(update={"obsolete_id": "not_present"})
    bad = (await evaluate([invalid]))[0]
    assert bad.rank and not bad.blocked and not bad.passed
    assert "旧法拦截率 | 100.0%（2/2）" in report(rows, EXTENDED, DEFAULT_CORPUS)


def test_report_scoring_with_miss_and_error():
    q = Question(query="a|b", expected="id")
    md = report(
        [Result(question=q, rank=2, passed=True), Result(question=q, error="failed")],
        SMOKE,
        SAMPLE,
    )
    assert "MRR@5 | 0.2500" in md and "Hit@5 | 50.0%" in md
    assert "failed" in md and r"a\|b" in md


@pytest.mark.asyncio
async def test_demo_upload_hold_review_and_restore(tmp_path: Path):
    app = create_app(
        Settings(mock_external_services=True, mock_corpus_path=DEFAULT_CORPUS)
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        files = generate(tmp_path)
        assert len(files) == 2
        for file, kind, stance in zip(
            files, ["劳动合同", "房屋租赁合同"], ["party_a", "party_b"], strict=True
        ):
            raw = (OUTPUT / file.name).read_bytes()
            parsed = await parse_contract(file.name, raw)
            assert parsed == await parse_contract(file.name, file.read_bytes())
            assert len(parsed.clauses) == 12 and "请勿签署" in parsed.text
            uploaded = await client.post(
                "/api/contract/upload", files={"file": (file.name, raw)}
            )
            info = uploaded.raise_for_status().json()
            assert info["contract_type"] == kind and info["total_clauses"] == 12
            thread = info["thread_id"]
            path = f"/api/threads/{thread}/state"
            state = (await client.get(path)).json()
            assert state["interrupts"][0]["task_type"] == "contract"
            res = await client.post(
                "/api/contract/review/stream",
                json={
                    "thread_id": thread,
                    "contract_id": info["contract_id"],
                    "party_stance": stance,
                },
            )
            events = [
                json.loads(line[5:])
                for line in res.text.splitlines()
                if line.startswith("data:")
            ]
            assert events[-1]["event_type"] == "done"
            result = events[-1]["payload"]
            assert result["risk_counts"]["high"] >= 1 and result["stance"] == stance
            assert any(
                x["citation_verified"] and x["suggested_revision"]
                for x in result["risk_items"]
                if x["risk_level"] == "high"
            )
            restored = (await client.get(path)).json()
            assert restored["contract_report"]["risk_items"] == result["risk_items"]
