"""冻结题集的配额、金额和计分边界。"""

import json
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal

import pytest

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
