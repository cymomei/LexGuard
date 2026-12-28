"""在 LexGuard 根目录执行。读取原交付数据、离线原始语料及种子，不连接外部服务。"""

import argparse
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path.cwd()))
from backend.ingestion.loader import SEED_PATH, KnowledgeChunk, load_jsonl
from backend.retrieval.service import SparseIndex

p = argparse.ArgumentParser()
p.add_argument("--input", type=Path, required=True, help="原 data/corpus 目录")
p.add_argument(
    "--clc", type=Path, required=True, help="包含 laws 和 guiding-cases 的原始语料目录"
)
p.add_argument("--out", type=Path, required=True, help="输出到新目录")
args = p.parse_args()
C = args.clc
D = args.input
out = args.out
if out.resolve() == D.resolve():
    raise ValueError("必须指定独立输出位置")
if out.exists() and any(out.iterdir()):
    raise FileExistsError(out)
out.mkdir(exist_ok=True, parents=True)
data = out / "data" / "corpus"
logs = out / "audit"
data.mkdir(parents=True)
logs.mkdir()


def need(ok, msg):
    if not ok:
        raise ValueError(msg)


def read(file):
    return json.loads(file.read_text(encoding="utf-8-sig"))


def load(file):
    return [json.loads(s) for s in file.read_text(encoding="utf-8-sig").splitlines()]


def save(file, body):
    file.write_text(body, encoding="utf-8", newline="\n")


def dump(file, obj):
    save(file, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def lines(file, items):
    save(
        file,
        "".join(
            json.dumps(x, ensure_ascii=False, separators=(",", ":")) + "\n"
            for x in items
        ),
    )


def sha(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


def key(r):
    return r["title"], r["article_no"], r["validity_status"], r["effective_date"]


def count(group):
    return dict(
        Counter(
            "指导案例"
            if x["doc_type"] == "guiding_case"
            else x["validity_status"] + "法条"
            for x in group
        )
    )


raw = D / "legal_knowledge.jsonl"
sample = D / "sample_200.jsonl"
orig = load(raw)
s0 = load(sample)
seed = load(SEED_PATH)
need(
    len(orig) == 3296 and len(s0) == 200 and len(seed) == 24,
    "此版本仅适用于当前交付批次和 24 条原始种子",
)
old = {r["chunk_id"]: r for r in orig}
need(
    len(old) == len(orig) and all(old[x["chunk_id"]] == x for x in s0),
    "输入主键或样本不一致",
)
statutes = [x.copy() for x in orig if x["doc_type"] == "statute"]
seed_id = {key(s): s["chunk_id"] for s in seed if s["doc_type"] == "statute"}
seen = set(map(key, statutes))
extra = [s.copy() for s in seed if s["doc_type"] == "statute" and key(s) not in seen]
need(len(extra) == 3, "种子变化，请重新核对")
statutes.extend(extra)
titles = {r["title"][1:-1] for r in statutes if r["validity_status"] == "现行有效"}
catalog = {}
for f in sorted((C / "laws").glob("*.json")):
    # 只为匹配的法规建立索引
    obj = read(f)
    if not isinstance(obj, dict) or obj.get("title") not in titles:
        continue
    t = obj["title"]
    need(t not in catalog and obj["status"] == "effective", t)
    catalog[t] = (f.name, obj, {a["displayNumber"]: a for a in obj["articles"]})
need(set(catalog) == titles, "缺少法规原始文件")
ref = {
    "停止参照": "https://www.court.gov.cn/fabu/xiangqing/282441.html",
    "停止参照2026": "https://www.court.gov.cn/fabu/xiangqing/508031.html",
    "废止第一款": "https://www.court.gov.cn/zixun/xiangqing/472691.html",
    "合同法": "https://www.audit.gov.cn/n7/n34/n58/c109664/content.html",
    "婚姻法": "https://public.huiji.gov.cn/D0107Y/1270136.jhtml",
}
history = []
change = []
mapping = {}
sources = {}
counters = Counter()
sections = defaultdict(list)
group = defaultdict(list)
for r in statutes:
    cid = r["chunk_id"]
    title = r["title"]
    t = title[1:-1]
    new = seed_id.get(key(r), cid)
    if cid != new:
        mapping[cid] = new
        r["chunk_id"] = new
    if r["validity_status"] == "已废止":
        law = t.removeprefix("中华人民共和国")
        url = ref[law]
        sources[title] = {
            "url": url,
            "input": "LexGuard seed / LawRefBook",
            "失效日期": "2021-01-01",
        }
        r["parent_context"] = (
            r["parent_context"].split("\n来源：")[0]
            + "\n历史版本，已废止。仅供历史对照。"
        )
    else:
        file, obj, index = catalog[t]
        a = index[r["article_no"]]
        effective = obj["effectiveDate"]
        if not effective and cid == "statute_labor_reg_020":
            need(obj["articles"][-1]["text"] == "本条例自公布之日起施行。", cid)
            effective = obj["promulgationDate"]
        need(
            a["text"].strip() == r["content"] and effective == r["effective_date"], cid
        )
        url = obj["source"]["officialUrl"]
        need(url.startswith("https://flk.npc.gov.cn/"), file)
        sources[title] = {
            "url": url,
            "input": "laws/" + file,
            "source_id": obj["source"]["recordId"],
            "effective_date": r["effective_date"],
        }
        if cid == "statute_labor_reg_020":
            r["parent_context"] = title + " -> " + " / ".join(a["path"])
        if cid.startswith("statute_law_53a9a5fd_"):
            r["category"] = "合同纠纷"
        if cid.startswith("statute_civil_code_"):
            n = int(cid[-4:])
            if n in (1259, 1260):
                r.update(category="民事总则", parent_context=title + " -> 附则")
            elif "第十二章借款合同" in r["parent_context"]:
                r["category"] = "借款合同"
            elif "第十四章租赁合同" in r["parent_context"]:
                r["category"] = "租赁合同"
            elif "第十三章保证合同" in r["parent_context"]:
                r["category"] = "担保纠纷"
            elif "第九章买卖合同" in r["parent_context"]:
                r["category"] = "买卖合同"
            elif "建设工程合同" in r["parent_context"]:
                r["category"] = "建设工程"
            elif "物业服务合同" in r["parent_context"]:
                r["category"] = "物业服务"
        if new in seed_id.values():
            label = next(x["category"] for x in seed if x["chunk_id"] == new)
            if label in ("民间借贷", "房屋租赁"):
                r["category"] = label
        if cid == "statute_law_14710166_0032":
            first, second = r["content"].split("\n")
            need(
                first.startswith("用人单位与其招用的")
                and second.startswith("企业停薪留职人员"),
                "核对第三十二条",
            )
            history.append(
                {
                    "原ID": cid,
                    "原因": "第一款自2025-09-01起废止，第二款保留",
                    "依据": ref["废止第一款"],
                    "排除文本": first,
                }
            )
            r.update(
                article_no="第三十二条第二款",
                content=second,
                parent_context=title
                + " -> 第三十二条第二款。第一款已于2025-09-01废止，见劳动争议司法解释（二）第二十一条。",
            )
        if sections[t]:
            r["parent_context"] = title + " -> " + " / ".join(sections[t])
            counters["恢复章节路径"] += 1
        text = r["content"]
        clean = re.sub(r"\nPAGE\nPAGE 126$", "", text)
        if clean != text:
            counters["清除页码"] += 1
        if clean.endswith("\n附 则"):
            need(cid == "statute_civil_code_1258", cid)
            clean = clean.removesuffix("\n附 则")
            counters["分离后续标题"] += 1
        if clean[-1] != "。":
            base, *heads = clean.split("。\n")[-1].split("\n")
            heads = [base] + heads
            need(
                r["law_level"] == "司法解释"
                and all(
                    re.fullmatch(
                        r"(?:[一二三四五六七八九十]+、|（[一二三四五六七八九十]+）)[\u4e00-\u9fff]{1,30}",
                        h,
                    )
                    for h in heads
                ),
                cid + "未识别的末尾",
            )
            clean = clean[: -len("\n".join(heads)) - 1]
            for h in heads:
                sections[t] = sections[t][:1] + [h] if h.startswith("（") else [h]
            counters["分离后续标题"] += 1
        r["content"] = clean
    r["source_url"] = url
    need(r["content"].endswith("。") and "PAGE" not in r["content"], cid)
    group[title].append(r)

# 按案由人工分组，避免将当事人名称中的“公司”当作案由
label_groups = {
    "劳动争议": [18, 179, 180, 181, 182, 183, 184, 185, 190, 237, 238, 239, 240],
    "合同纠纷": [1, 33, 64, 166, 189],
    "公司纠纷": [8, 10, 15, 67, 96],
    "消费者权益": [17, 23],
    "保险纠纷": [25, 52, 74],
    "担保纠纷": [54, 109],
    "知识产权与竞争": [
        30,
        46,
        47,
        48,
        49,
        55,
        58,
        78,
        79,
        80,
        81,
        82,
        83,
        84,
        85,
        86,
        92,
        100,
        115,
        157,
        158,
        159,
        160,
        161,
    ],
    "海事海商": [31, 108, 110, 112, 127],
    "环境资源": [75, 128, 129, 130, 131, 132, 134, 135, 173, 174, 175],
    "执行与民事程序": [
        2,
        7,
        34,
        35,
        36,
        37,
        56,
        68,
        148,
        149,
        150,
        151,
        152,
        153,
        154,
        155,
        156,
    ],
    "金融借款": [53, 57, 95, 168, 249],
    "金融纠纷": [111, 169],
    "破产纠纷": [73, 163, 164, 165],
    "人格权纠纷": [142, 143, 227, 265, 266],
    "侵权责任": [19, 24, 264],
    "婚姻家庭": [228, 229],
    "继承纠纷": [50],
    "物权纠纷": [65],
    "买卖合同": [107, 167],
    "房屋买卖": [72],
    "房屋租赁": [170],
    "建设工程": [171],
    "仲裁司法审查": [196, 197, 198],
    "运输合同": [51],
    "劳务合同": [201],
}
labels = {i: k for k, ids in label_groups.items() for i in ids}
need(len(labels) == sum(map(len, label_groups.values())) == 120, "案由表与批次不符")
excluded = {9, 20, 123, 136, 139, 204}
add = {201, 227, 228, 229, 237, 238, 239, 240, 249, 264, 265, 266}
oldcase = {int(x["chunk_id"][-3:]): x for x in orig if x["doc_type"] == "guiding_case"}
need(set(labels) == (set(oldcase) - excluded) | add, "案例覆盖错误")
for n in sorted(set(oldcase) & excluded):
    history.append(
        {
            "原ID": oldcase[n]["chunk_id"],
            "标题": oldcase[n]["title"],
            "原因": "不再参照，原裁判仍有效",
            "依据": ref["停止参照" if n in (9, 20) else "停止参照2026"],
        }
    )

cases = []
case_src = {}


def extract(s, limit):
    if len(s) <= limit:
        return s
    # 只作连续摘录，保留省略标记，优先自然句界。
    cap = limit - 5
    stop = max(s.rfind(ch, 0, cap) for ch in "。！？")
    if stop < cap * 0.52:
        stop = max(s.rfind(ch, 0, cap) for ch in "，；、")
    return s[: stop + 1 if stop >= cap * 0.52 else cap] + "〔节选〕"


for n in sorted(labels):
    f = "guiding-cases/guiding-" + str(n) + ".json"
    obj = read(C / f)
    need(
        obj["number"] == n and obj["sourceUrl"].startswith("https://www.court.gov.cn/"),
        n,
    )
    issued = date(
        *map(int, re.search(r"(\d{4})年(\d+)月(\d+)日发布", obj["issuedLine"]).groups())
    ).isoformat()
    cid = f"case_guiding_{n:03d}"
    url = obj["sourceUrl"]
    body = (
        "【关键词】"
        + "、".join(obj["keywords"])
        + "\n【裁判要点】"
        + "".join(obj["gist"])
    )
    if n in oldcase:
        prev = oldcase[n]
        need(prev["content"] == body and prev["title"] == obj["title"], cid)
        counters["按发布行修正日期"] += int(issued != prev["effective_date"])
    facts = "".join(obj["facts"])
    result = "".join(obj["result"])
    related = "；".join(obj["relatedLaws"])
    need(facts and result and related and obj["gist"], cid)
    template = (
        "【基本案情】{}\n【裁判结果】{}\n【关联法条】"
        + related
        + "\n所引条文按案例发布时记载，当前适用性须另核。"
    )
    budget = 1500 - len(template.format("", "")) - len("\n来源：" + url)
    # 完整保留裁判结果和关联法条，压缩仅作用于案情
    need(budget - len(result) > 170, cid)
    parent = template.format(extract(facts, budget - len(result)), result)
    counters["案情节选"] += int("〔节选〕" in parent)
    cases.append(
        {
            "chunk_id": cid,
            "doc_type": "guiding_case",
            "title": obj["title"],
            "article_no": f"指导案例{n}号",
            "category": labels[n],
            "validity_status": "现行有效",
            "law_level": "指导性案例",
            "effective_date": issued,
            "content": body,
            "parent_context": parent,
            "source_url": url,
        }
    )
    case_src[cid] = {
        "input": f,
        "source_url": url,
        "issued": issued,
        "web_date": obj["publishedAt"],
        "issued_line": obj["issuedLine"],
    }

allrows = statutes + cases
idx = {r["chunk_id"]: r for r in allrows}
need(
    len(idx) == len(allrows) and {s["chunk_id"] for s in seed} <= idx.keys(),
    "主键冲突或遗漏种子",
)
need(
    len({(x["title"], x["article_no"], x["effective_date"]) for x in allrows})
    == len(idx),
    "重复版本",
)
need(not any(f"case_guiding_{n:03d}" in idx for n in excluded), "案例未排除")
for r in allrows:
    row = KnowledgeChunk.model_validate(r)
    need(str(row.source_url) in row.parent_context, r["chunk_id"])
    if r["doc_type"] == "guiding_case":
        need(len(row.parent_context) <= 1500, r["chunk_id"])
    need(row.content == r["content"], r["chunk_id"])
    need(
        not re.search(
            r"[\ufffd\x00-\x08\x0b\x0c\x0e-\x1f]", row.content + row.parent_context
        ),
        r["chunk_id"],
    )
for x in orig:
    rid = mapping.get(x["chunk_id"], x["chunk_id"])
    if rid not in idx:
        continue
    diff = {
        k: {"old": x[k], "new": idx[rid][k]}
        for k in x
        if x[k] != idx[rid][k] and k != "parent_context"
    }
    if x["parent_context"] != idx[rid]["parent_context"]:
        diff["parent_context"] = "已更新，详见同 ID 记录"
    if diff:
        change.append({"id": x["chunk_id"], "changes": diff})


# 固定样本配额，保留原比例，同时覆盖种子、优先场景与所有现行文件
def choose(pool, must, n):
    kept = [r for r in pool if r["chunk_id"] in must]
    other = [r for r in pool if r["chunk_id"] not in must]
    left = n - len(kept)
    need(0 <= left <= len(other), "配额不符")
    return kept + [other[(2 * i + 1) * len(other) // (2 * left)] for i in range(left)]


must = {s["chunk_id"] for s in seed}
for prefix, nums in {
    "civil_code": [496, 506, 679, 703, 731, 734, 1260],
    "labor_contract_law": [7, 10, 25, 38, 39, 41, 50, 82],
    "law_89a38482": [7, 19, 21],
    "law_14710166": [32],
    "law_1575d9ff": [26, 28, 29],
    "contract_law_1999": [114],
}.items():
    must.update(f"statute_{prefix}_{n:04d}" for n in nums)
must.update(
    f"case_guiding_{n:03d}" for n in [166, 170, 179, 180, 184, 237, 238, 239, 240]
)
for title, rows in group.items():
    if rows[0]["validity_status"] == "现行有效" and not any(
        r["chunk_id"] in must for r in rows
    ):
        must.add(rows[0]["chunk_id"])
need(must <= idx.keys(), str(must - idx.keys()))
cur = [x for x in statutes if x["validity_status"] == "现行有效"]
past = [x for x in statutes if x["validity_status"] == "已废止"]
sample_ids = {
    x["chunk_id"]
    for x in choose(cur, must, 162) + choose(past, must, 24) + choose(cases, must, 14)
}
small = [r for r in allrows if r["chunk_id"] in sample_ids]
need(
    len(small) == 200 and count(small) == count(s0) and must <= sample_ids,
    "样本校验失败",
)
main = data / raw.name
mini = data / sample.name
lines(main, allrows)
lines(mini, small)
for path, entries in [(main, allrows), (mini, small)]:
    valid = load_jsonl(path)
    need([e.chunk_id for e in valid] == [e["chunk_id"] for e in entries], path)
    need(
        all(e.validity_status == "现行有效" or e.doc_type == "statute" for e in valid),
        path,
    )
dump(logs / "sources.json", {"statutes": sources, "cases": case_src, "checks": ref})
dump(logs / "id_map.json", mapping)
dump(logs / "excluded.json", history)
lines(logs / "changes.jsonl", change)
counts = {
    "total_rows": len(allrows),
    "groups": count(allrows),
    "by_doc_type": dict(Counter(r["doc_type"] for r in allrows)),
    "by_validity": dict(Counter(r["validity_status"] for r in allrows)),
    "by_level": dict(Counter(r["law_level"] for r in allrows)),
    "by_category": dict(Counter(r["category"] for r in allrows)),
    "by_statute": {k: len(v) for k, v in group.items()},
    "sample_rows": len(small),
    "sample_groups": count(small),
    "sample_by_title": dict(Counter(r["title"] for r in small)),
    "full_file_bytes": main.stat().st_size,
    "unique_ids": len(idx),
    "source_url_rows": sum(bool(x["source_url"]) for x in allrows),
}
dump(data / "stats.json", counts)
review = {
    "input_rows": len(orig),
    "input_counts": count(orig),
    "original_ending_ellipsis": sum(
        r["parent_context"].endswith("…") for r in oldcase.values()
    ),
    "original_missing_related": sum(
        "【关联法条】" not in r["parent_context"] for r in oldcase.values()
    ),
    "original_missing_results": sum(
        "【裁判结果】" not in r["parent_context"] for r in oldcase.values()
    ),
    "original_missing_source": sum(not r.get("source_url") for r in orig),
    "repairs": counters,
    "added_seed_ids": [x["chunk_id"] for x in extra],
    "added_cases": sorted(add),
    "excluded_cases": sorted(set(oldcase) & excluded),
    "mapped_ids": len(mapping),
    "source_changes": len(change),
    "sample_seed_count": len(sample_ids & {x["chunk_id"] for x in seed}),
    "original_sha256": sha(raw),
    "original_sample_sha256": sha(sample),
    "seed_sha256": sha(SEED_PATH),
    "output_sha256": sha(main),
    "sample_sha256": sha(mini),
}
dump(logs / "checks.json", review)
print(counts["groups"], review)

allrows = load_jsonl(out / "data/corpus/legal_knowledge.jsonl")
rows = [x for x in allrows if x.validity_status == "现行有效"]
idx = SparseIndex(rows)
check = []
for q, target in [
    ("劳动合同法 第四十七条 经济补偿", "statute_labor_047"),
    ("劳动合同法实施条例 第二十条 上一个月的工资标准", "statute_labor_reg_020"),
    ("民法典 第七百一十二条 维修义务", "statute_civil_712"),
    ("民法典 第六百七十条 预先扣除利息", "statute_civil_670"),
    ("民间借贷 第二十五条 一年期贷款市场报价利率四倍", "statute_loan_025"),
    ("劳动争议司法解释（二）第十九条 社会保险", "statute_law_89a38482_0019"),
    ("指导案例237号 确认劳动关系", "case_guiding_237"),
    ("指导案例190号 竞业限制", "case_guiding_190"),
    ("劳动合同法 第十九条 试用期", "statute_labor_019"),
    ("民法典第五百八十五条 违约金", "statute_civil_585"),
]:
    top = idx.ranked_ids(q, 5)
    check.append(
        {
            "query": q,
            "expected": target,
            "top5": top,
            "rank": top.index(target) + 1 if target in top else None,
        }
    )
    print(target, check[-1]["rank"])
print("count", len(rows))
(out / "audit" / "sparse_checks.json").write_text(
    json.dumps(check, ensure_ascii=False, indent=2), encoding="utf8", newline="\n"
)
