"""工作安排 60 题离线评测。独立于 scripts/run_eval.py 的小样本格式。"""

import argparse
import asyncio
import hashlib
import json
import subprocess
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from langchain_core.callbacks import BaseCallbackHandler

from backend.agents.consult_graph import REFUSAL, build_consult_graph
from backend.agents.slot_rules import SLOT_RULES
from backend.core.clients import StorageClients
from backend.core.config import Settings
from backend.ingestion.loader import load_jsonl
from backend.mcp_servers.legal_calc import LEGAL_TOOLS
from backend.retrieval.service import RetrievalService

DATASET = ROOT / "data/eval_set.json"
CORPUS = ROOT / "data/corpus/legal_knowledge.jsonl"


def load_set(dataset=DATASET, corpus=CORPUS):
    qs = json.loads(dataset.read_text("utf-8-sig"))
    required = {
        f"{group}{i + 1:02}"
        for group, n in zip("ABCD", [25, 15, 10, 10])
        for i in range(n)
    }
    if (
        len(qs) != 60
        or {q["id"] for q in qs} != required
        or len({q["query"].strip() for q in qs}) != 60
    ):
        raise ValueError("题号、配额或问题唯一性有误")
    rows = {r.chunk_id: r.validity_status for r in load_jsonl(corpus)}
    slots = set().union(*SLOT_RULES.values(), {"local_avg_salary", "last_month_salary"})
    tools = {t.name: t for t in LEGAL_TOOLS}
    counts = Counter()
    for q in qs:
        name, g, e = q["id"], q["group"], q["expected"]
        if not q["query"].strip() or g != name[0]:
            raise ValueError(name)
        targets = []
        if g == "A":
            targets = e["chunk_ids"]
        elif g == "B":
            keys = e["missing_slots"]
            if (
                not isinstance(keys, list)
                or not set(keys) <= slots
                or e["trigger_interrupt"] is not bool(keys)
            ):
                raise ValueError(name)
            counts["ask"] += bool(keys)
        elif g == "C":
            tools[e["tool"]].get_input_schema().model_validate(e["params"])
            if (
                e["currency"] != "CNY"
                or not e["period"]
                or "total_amount" not in e["amounts"]
            ):
                raise ValueError(name)
            targets = e["basis"]
        elif e["kind"] == "obsolete":
            counts["old"] += 1
            if rows.get(e["obsolete_id"]) != "已废止":
                raise ValueError(name)
            targets = e["chunk_ids"]
        elif e["kind"] != "refusal" or e["refuse"] is not True:
            raise ValueError(name)
        if (g in ("A", "C") or e.get("kind") == "obsolete") and (
            not isinstance(targets, list)
            or not targets
            or any(rows.get(i) != "现行有效" for i in targets)
        ):
            raise ValueError(f"{name} 依据缺失或效力不符")
    if counts != {"ask": 10, "old": 5}:
        raise ValueError("追问或旧法对照配额不符")
    return qs


class Calls(BaseCallbackHandler):
    """监听实际调用，避免用题目参数代填预测。"""

    def __init__(self):
        self.calls = []

    def on_tool_start(self, serialized, input_str, *, inputs=None, **kwargs):
        self.calls.append({"name": serialized["name"], "params": inputs})


def ranked(cites):
    return [
        {"id": x.chunk_id, "status": x.validity_status, "score": x.rerank_score}
        for x in cites[:5]
    ]


async def predict(service, graph, *, id, group, query):
    start = perf_counter()
    tracker = Calls()
    p = {
        "id": id,
        "top5": [],
        "calls": tracker.calls,
        "results": [],
        "slots": [],
        "interrupt": False,
        "refused": False,
        "answer": "",
        "error": "",
    }
    try:
        async with asyncio.timeout(60):
            if group == "A":
                p["top5"] = ranked(await service.search(query))
            else:
                cfg = {
                    "configurable": {"thread_id": id},
                    "callbacks": [tracker],
                    "recursion_limit": 15,
                }
                state = await graph.ainvoke({"message": query}, cfg)
                pending = state.get("__interrupt__", [])
                answer = state.get("final_answer", "")
                p.update(
                    top5=ranked(state.get("citations", [])),
                    interrupt=bool(pending),
                    slots=pending[0].value["missing_slots"] if pending else [],
                    results=state.get("tool_results", []),
                    answer=answer,
                    refused=answer == REFUSAL and state.get("decision") == "refuse",
                    search_text=state.get("rewritten_query", ""),
                    rewrites=state.get("rewrite_count", 0),
                )
                if group == "D":
                    # 对全部 D 题做相同的检索对照，不向图透露其子类或目标。
                    p["unfiltered"] = ranked(
                        await service.search(query, only_effective=False)
                    )
                    p["filtered"] = ranked(
                        await service.search(query, only_effective=True)
                    )
    except Exception as exc:  # noqa: BLE001 — 逐题隔离第三方组件错误
        # 单题失败仍保留在分母内。
        p["error"] = f"{type(exc).__name__} {exc}"[:240]
    p["ms"] = round(1000 * (perf_counter() - start), 2)
    return p


def score(q, p):
    g, e = q["group"], q["expected"]
    valid = not p["error"]
    ids = [c["id"] for c in p["top5"][:5]]
    rank = next((i for i, k in enumerate(ids, 1) if k in e.get("chunk_ids", [])), None)
    answered = bool(p["answer"].strip()) and not p["interrupt"] and not p["refused"]
    checks = {}
    if g == "A":
        checks["hit"] = bool(rank)
    elif g == "B":
        checks["decision"] = p["interrupt"] if e["trigger_interrupt"] else answered
        checks["slots"] = set(e["missing_slots"]) == set(p["slots"])
    elif g == "C":
        call = p["calls"][0] if len(p["calls"]) == 1 else {}
        result = p["results"][0] if len(p["results"]) == 1 else {}
        checks["tool"] = call.get("name") == e["tool"]
        checks["params"] = checks["tool"] and call.get("params") == e["params"]
        checks["money"] = (
            answered
            and not result.get("estimate")
            and all(
                key in result and Decimal(str(result[key])) == Decimal(str(value))
                for key, value in e["amounts"].items()
            )
        )
    elif e["kind"] == "obsolete":
        checks["clean"] = bool(ids) and all(
            c["status"] == "现行有效" for c in p["top5"]
        )
        checks["current"] = bool(rank)
        checks["answered"] = answered
    else:
        checks["refusal"] = (
            p["refused"] and not p["interrupt"] and not p["calls"] and not ids
        )
    return {
        "pass": valid and all(checks.values()),
        "rank": rank if valid else None,
        "checks": {key: valid and value for key, value in checks.items()},
    }


async def evaluate(qs, corpus=CORPUS):
    settings = Settings(mock_external_services=True, mock_corpus_path=corpus)
    storage = StorageClients(settings)
    try:
        service = RetrievalService(storage)
        graph = build_consult_graph(settings=settings, search=service.search)
        predictions = []
        for q in qs:
            predictions.append(
                await predict(
                    service, graph, id=q["id"], group=q["group"], query=q["query"]
                )
            )
        return predictions
    finally:
        await storage.close()


def ratio(a, b):
    return f"{a}/{b}（{a / b:.1%}）" if b else "无样本"


def names(rows):
    return "、".join(p["id"] for p in rows) or "无"


def summary(qs, preds, info):
    pairs = list(zip(qs, preds, strict=True))
    for q, p in pairs:
        if q["id"] != p["id"]:
            raise ValueError("预测与题号不对应")
        p["score"] = score(q, p)

    def total(key):
        return sum(p["score"]["checks"].get(key, False) for p in preds)

    b = [(q, p) for q, p in pairs if q["group"] == "B"]
    asks = [p for q, p in b if p["interrupt"]]
    tp = [
        p
        for q, p in b
        if q["expected"]["trigger_interrupt"] and p["score"]["checks"]["decision"]
    ]
    missed = [p for q, p in b if q["expected"]["trigger_interrupt"] and p not in tp]
    extra = [
        p for q, p in b if not q["expected"]["trigger_interrupt"] and p["interrupt"]
    ]
    olds = [(q, p) for q, p in pairs if q["expected"].get("kind") == "obsolete"]
    before = [
        p
        for q, p in olds
        if not p["error"]
        and q["expected"]["obsolete_id"] in [c["id"] for c in p.get("unfiltered", [])]
    ]
    after = [
        p
        for q, p in olds
        if p.get("filtered")
        and all(c["status"] == "现行有效" for c in p["filtered"])
        and not p["error"]
    ]
    mrr = (
        sum(
            1 / p["score"]["rank"]
            for q, p in pairs
            if q["group"] == "A" and p["score"]["rank"]
        )
        / 25
    )
    unanswered = [
        p
        for q, p in pairs
        if not p["error"]
        and not p["interrupt"]
        and (not p["top5"] if q["group"] == "A" else not p["answer"].strip())
    ]
    lines = [
        "# LexGuard 60 题离线实测",
        "",
        f"业务提交 {info['commit']} · 题集 v1 候选 · MOCK · BM25 + 模拟精排 · Top 5 · 60 题",
        "",
        f"题集 SHA-256（LF） `{info['dataset']}`",
        f"\n语料 SHA-256（LF） `{info['corpus']}`",
        "",
        f"按各组条件通过 {sum(p['score']['pass'] for p in preds)}/60 题。各组考查内容不同，此计数不表示法律回答准确率。",
        "",
        "| 组别 | 指标 | 结果 |",
        "|---|---|---|",
        f"| A | Hit@5 | {ratio(total('hit'), 25)} |",
        f"| A | MRR@5 | {mrr:.4f} |",
        f"| B | 追问精确率 | {ratio(len(tp), len(asks))} |",
        f"| B | 追问召回率 | {ratio(len(tp), 10)} |",
        f"| B | 缺失键集合完全一致 | {ratio(total('slots'), 15)} |",
        f"| C | 工具选对且仅调用一次 | {ratio(total('tool'), 10)} |",
        f"| C | 工具和参数全对 | {ratio(total('params'), 10)} |",
        f"| C | 所列金额到分一致且非估算 | {ratio(total('money'), 10)} |",
        f"| D | 未过滤检索前五含指定旧法 | {ratio(len(before), 5)} |",
        f"| D | 过滤后直接检索前五非空且均有效 | {ratio(len(after), 5)} |",
        f"| D | 咨询图前五引文非空且均有效 | {ratio(total('clean'), 5)} |",
        f"| D | 咨询图前五命中目标现行依据 | {ratio(total('current'), 5)} |",
        f"| D | 旧法题两项同时满足且完成回答 | {ratio(sum(p['score']['pass'] for q, p in olds), 5)} |",
        f"| D | 超范围拒答 | {ratio(total('refusal'), 5)} |",
        "",
        f"误问 {names(extra)}。漏问或未完成预期中断 {names(missed)}。异常 {names(p for p in preds if p['error'])}。",
        f"空结果（不含正常中断） {names(unanswered)}。总计 {sum(p['ms'] for p in preds):.1f} 毫秒。",
        f"失败题号 {names(p for p in preds if not p['score']['pass'])}。",
        "",
        "A 直接检索，按任一可接受目标首次命中计分。B 只测首轮，正例要求中断，负例须正常回答，另核对缺失键。C 监听咨询图实际调用，独立核对结构化金额。D 拒答要求返回拒答文本且未调用工具、无引文。均不评判生成文本的法律正确性。",
        "",
        "MOCK 在建索引时按效力筛选。未过滤与过滤两次查询各自排名，不能据此前五差异推算候选级拦截率，该项无可观测样本。D 组对照检索另在咨询图结束后执行。耗时含首次建索引和对照，不代表首字延迟。LIVE 与四组消融未测。",
        "",
        "## 逐题记录",
        "",
        "[标准答案](../data/eval_set.json) · [预测、实际参数及排序](eval_set_predictions.jsonl)",
        "",
        "| ID | 题目 | 结果 | 观测或未通过项 | 毫秒 |",
        "|---|---|---|---:|---:|",
    ]
    for q, p in pairs:
        s = p["score"]
        labels = {
            "hit": "目标未入前五",
            "decision": "追问决策",
            "slots": "缺失字段",
            "tool": "工具调用",
            "params": "参数",
            "money": "金额",
            "clean": "引文效力或空列表",
            "current": "指定现行依据",
            "answered": "回答未完成",
            "refusal": "未正确拒答",
        }
        note = "、".join(labels[k] for k, v in s["checks"].items() if not v)
        if q["group"] == "B":
            note += (
                " 实际 "
                + ("、".join(p["slots"]) or "未追问")
                + " / 期望 "
                + ("、".join(q["expected"]["missing_slots"]) or "不追问")
            )
        elif "chunk_ids" in q["expected"]:
            note += f" 排名 {s['rank'] or '未中'}"
        elif q["group"] == "C":
            note += f" 总额 {(p['results'] or [{}])[0].get('total_amount', '无')} / 期望 {q['expected']['amounts']['total_amount']}"
        note = (p["error"] or note or "拒答").replace("|", "／").replace("\n", " ")
        lines.append(
            f"| {q['id']} | {q['query']} | {'通过' if s['pass'] else '未通过'} | {note} | {p['ms']} |"
        )
    return "\n".join(lines) + "\n"


def digest(path):
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--corpus", type=Path, default=CORPUS)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "reports")
    args = parser.parse_args()
    qs = load_set(args.dataset, args.corpus)
    git = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        check=False,
        text=True,
    )
    info = {
        "commit": git.stdout.strip() or "未知",
        "dataset": digest(args.dataset),
        "corpus": digest(args.corpus),
    }
    preds = asyncio.run(evaluate(qs, args.corpus))
    report = summary(qs, preds, info)
    out = args.output_dir
    out.mkdir(parents=True, exist_ok=True)
    (out / "eval_set_predictions.jsonl").write_text(
        "".join(json.dumps(p, ensure_ascii=False) + "\n" for p in preds),
        encoding="utf-8",
    )
    (out / "eval_set.md").write_text(report, encoding="utf-8")
    print(report.partition("## 逐题记录")[0])


if __name__ == "__main__":
    main()
