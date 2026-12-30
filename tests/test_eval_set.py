"""冻结题集的配额、金额和计分边界。"""

import json
import sys
from collections import Counter
from contextlib import asynccontextmanager
from decimal import ROUND_HALF_UP, Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts import evaluate as runner
from scripts.evaluate import evaluate, load_set, score


@pytest.fixture(scope="module")
def questions():
    return {q["id"]: q for q in load_set()}


def test_manifest_and_references(questions, tmp_path):
    assert Counter(q["group"] for q in questions.values()) == {
        "A": 25,
        "B": 15,
        "C": 10,
        "D": 10,
    }
    items = list(questions.values())
    bad = tmp_path / "bad.json"
    items[0] = {**items[0], "expected": {"chunk_ids": ["statute_old_contract_220"]}}
    bad.write_text(json.dumps(items), encoding="utf8")
    with pytest.raises(ValueError, match="A01"):
        load_set(bad)


def test_reference_arithmetic(questions):
    # 从题设重算金额，不通过被测工具生成预期。
    for q in questions.values():
        if q["group"] != "C":
            continue
        e = q["expected"]
        p = e["params"]
        if "work_months" in p:
            n = p["work_months"]
            units = n // 12 + (0 if n % 12 == 0 else 0.5 if n % 12 < 6 else 1)
            wage = p["avg_monthly_salary"]
            if wage > 3 * p["local_avg_salary"]:
                wage = 3 * p["local_avg_salary"]
                units = min(units, 12)
            mode = p["termination_type"]
            extra = p["last_month_salary"] if mode == "N+1" else 0
            total = wage * units * (2 if mode == "2N" else 1) + extra
            assert e["amounts"] == {
                "salary_base": wage,
                "notice_pay": extra,
                "total_amount": total,
            }
        else:
            base = p["principal_promised"] - p["pre_deducted_fee"]
            rate = Decimal(str(p["agreed_annual_rate"]))
            limit = 4 * Decimal(str(p["lpr_1y"]))

            def interest(r, amount=base, days=p["borrow_days"]):
                return (amount * r * days / 365).quantize(
                    Decimal(".01"), rounding=ROUND_HALF_UP
                )

            due = interest(min(rate, limit))
            assert {k: Decimal(str(v)) for k, v in e["amounts"].items()} == {
                "actual_principal": base,
                "protected_interest": due,
                "excess_interest": interest(rate) - due,
                "total_amount": base + due,
            }


def test_first_acceptable_hit_and_empty_filter(questions):
    q = questions["A09"]
    p = {
        "answer": "完成",
        "refused": False,
        "interrupt": False,
        "error": "",
        "top5": [],
    }
    assert not score(questions["D01"], p)["pass"]
    p["top5"] = [{"id": "无关", "status": "现行有效"}] * 5
    p["top5"].append({"id": q["expected"]["chunk_ids"][0], "status": "现行有效"})
    assert not score(q, p)["pass"]
    p["top5"].insert(1, {"id": q["expected"]["chunk_ids"][1], "status": "现行有效"})
    assert score(q, p)["rank"] == 2
    p["error"] = "TimeoutError"
    assert not score(q, p)["pass"]


@pytest.mark.asyncio
async def test_graph_observation_without_answers(questions):
    qs = [questions[i] for i in ["B03", "C06", "D01", "D06"]]
    inputs = [{k: q[k] for k in ("id", "group", "query")} for q in qs]
    preds = await evaluate(inputs)
    for q, p in zip(qs, preds, strict=True):
        assert score(q, p)["pass"], p
    p = preds[1]
    p["calls"][0]["params"]["work_months"] = 170
    assert not score(qs[1], p)["checks"]["params"]
    p["results"][0]["total_amount"] += 0.01
    assert not score(qs[1], p)["checks"]["money"]
    preds[2]["top5"].append({"id": "历史", "status": "已废止"})
    preds[2]["top5"].insert(0, preds[2]["top5"].pop())
    assert not score(qs[2], preds[2])["pass"]
    preds[3]["refused"] = False
    assert not score(qs[3], preds[3])["pass"]


def test_subset_cli_defaults_to_mock(monkeypatch, tmp_path):
    monkeypatch.setenv("MOCK_EXTERNAL_SERVICES", "false")
    monkeypatch.setattr(
        sys,
        "argv",
        ["evaluate.py", "--ids", "d06, B03,d06", "--output-dir", str(tmp_path)],
    )
    runner.main()
    report = (tmp_path / "eval_set.md").read_text("utf8")
    assert "MOCK" in report and "通过 2/2 题" in report
    assert "| A | MRR@5 | 无样本 |" in report
    assert "| B | 追问召回率 | 1/1（100.0%） |" in report
    assert "| D | 超范围拒答 | 1/1（100.0%） |" in report
    lines = (tmp_path / "eval_set_predictions.jsonl").read_text("utf8").splitlines()
    assert [json.loads(line)["id"] for line in lines] == ["D06", "B03"]


def test_reject_unknown_or_empty_subset(questions):
    for ids in ("A25,A26", "", "D01,,B02"):
        with pytest.raises(ValueError, match="题号"):
            runner.select_questions(list(questions.values()), ids)


def test_subset_hit_denominators(questions):
    rows = []
    for key in ("C01", "C02", "D04", "D06"):
        q = questions[key]
        targets = q["expected"].get("basis") or q["expected"].get("chunk_ids", [])
        p = {
            "score": {"pass": True},
            "ms": 10,
            "error": "",
            "top5": [{"id": k, "status": "现行有效"} for k in targets],
        }
        rows.append((q, p))
    rows[0][1]["top5"] = []
    assert list(runner.group_metrics(rows)) == [
        ("C", "2/2（100.0%）", "1/2（50.0%）", 10),
        ("D", "2/2（100.0%）", "1/1（100.0%）", 10),
    ]


@pytest.mark.asyncio
async def test_live_requires_real_checkpoint(questions, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-only")
    health = dict.fromkeys(("milvus", "mongodb", "minio"), "ok")
    monkeypatch.setattr(runner.StorageClients, "health", AsyncMock(return_value=health))
    # pytest 环境下 open_checkpointer 固定回退到内存。
    with pytest.raises(RuntimeError, match="MongoDB"):
        await evaluate([questions["A01"]], live=True)


@pytest.mark.asyncio
async def test_live_isolated_threads_and_error_cleanup(questions, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-only")
    health = {"milvus": "ok", "mongodb": "ok", "minio": "error"}
    monkeypatch.setattr(runner.StorageClients, "health", AsyncMock(return_value=health))
    saver = MagicMock(spec=runner.MongoDBSaver)

    @asynccontextmanager
    async def checkpoint(settings):
        assert not settings.mock_external_services
        yield saver

    graph = MagicMock()
    graph.ainvoke = AsyncMock(
        side_effect=[TimeoutError("private"), {"final_answer": "完成"}]
    )
    monkeypatch.setattr(runner, "open_checkpointer", checkpoint)
    monkeypatch.setattr(runner, "build_consult_graph", lambda **kwargs: graph)
    info = {}
    rows = await evaluate([questions["B01"], questions["B02"]], live=True, info=info)
    assert info["live"] and info["health"] == health
    assert [r["error"] for r in rows] == ["TimeoutError", ""]
    threads = [
        call.args[1]["configurable"]["thread_id"]
        for call in graph.ainvoke.await_args_list
    ]
    assert threads[0].startswith("eval-live:") and threads[0].endswith(":B01")
    assert threads[1] == threads[0].removesuffix("B01") + "B02"
    assert [call.args[0] for call in saver.adelete_thread.await_args_list] == threads
