"""从已双源比对的正文构建民事诉讼法、仲裁法增量，并保留原语料的 ID。"""

import hashlib
import json
import re
from collections import Counter
from pathlib import Path

from backend.ingestion.loader import KnowledgeChunk, load_jsonl

DATA = Path(__file__).resolve().parents[1] / "data"
CORPUS = DATA / "corpus"
AUDIT = DATA / "audit"
LAWS = {
    "civil_procedure": ("民事诉讼法", "民事诉讼", "2024-01-01", 306),
    "arbitration": ("仲裁法", "商事仲裁", "2026-03-01", 96),
}
NUMBER = r"第[一二三四五六七八九十百零]+"
HEADER = re.compile(rf"{NUMBER}([编章节]).+")
ARTICLE = re.compile(rf"({NUMBER}条) (.+)")


def article_no(n):
    digits = "零一二三四五六七八九"
    h, rem = divmod(n, 100)
    t, u = divmod(rem, 10)
    s = digits[h] + "百" if h else ""
    if t:
        s += (digits[t] if h or t > 1 else "") + "十"
    elif h and u:
        s += "零"
    return "第" + s + (digits[u] if u else "") + "条"


def split(text, count):
    path = ["", "", ""]
    rows = []
    for line in text.splitlines():
        if m := HEADER.fullmatch(line):
            pos = "编章节".index(m[1])
            path[pos:] = [line] + [""] * (2 - pos)
        elif m := ARTICLE.fullmatch(line):
            if m[1] != article_no(len(rows) + 1) or not path[1]:
                raise ValueError(f"条号或章节异常 {line[:28]}")
            rows.append((tuple(path), m[1], [m[2]]))
        elif rows and line and tuple(path) == rows[-1][0]:
            rows[-1][2].append(line)
        else:
            raise ValueError(f"无法归属的段落 {line[:28]}")
    if len(rows) != count:
        raise ValueError(f"预期 {count} 条，得到 {len(rows)} 条")
    return rows


def chunks(stem, text, url):
    name, category, date, count = LAWS[stem]
    title = f"《中华人民共和国{name}》"
    rows = split(text, count)
    for i, (path, no, paragraphs) in enumerate(rows):
        context = [title + " -> " + " / ".join(filter(None, path))]
        for j in (i - 1, i + 1):
            if 0 <= j < count and rows[j][0] == path:
                _, ref, parts = rows[j]
                excerpt = parts[0].split("。", 1)[0]
                if len(excerpt) <= 90 and "。" in parts[0]:
                    context.append(f"相邻条文摘录（{ref}）{excerpt}。")
        yield {
            "chunk_id": f"statute_{stem}_{i + 1:04d}",
            "doc_type": "statute",
            "title": title,
            "article_no": no,
            "category": category,
            "validity_status": "现行有效",
            "law_level": "法律",
            "effective_date": date,
            "content": "\n".join(paragraphs),
            "parent_context": "\n".join(context),
            "source_url": url,
        }


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def save(path, data):
    if not isinstance(data, str):
        data = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(data, encoding="utf8", newline="\n")
    tmp.replace(path)


def main():
    refs = read(AUDIT / "procedure_sources.json")
    sources = read(AUDIT / "sources.json")
    delta = []
    for stem in LAWS:
        file = DATA / "sources" / f"{stem}.txt"
        text = file.read_text(encoding="utf8")
        ref = refs[stem]
        if sha(text) != ref["sha256_lf"]:
            raise ValueError(f"原文校验值不匹配 {stem}")
        url = ref["sources"][0]["url"]
        rows = list(chunks(stem, text, url))
        recovered = "".join(r["article_no"] + " " + r["content"] + "\n" for r in rows)
        body = "".join(s + "\n" for s in text.splitlines() if not HEADER.fullmatch(s))
        if recovered != body:
            raise ValueError(f"正文无法还原 {stem}")
        delta.extend(rows)
        sources["statutes"][rows[0]["title"]] = {
            "url": url,
            "input": file.relative_to(DATA).as_posix(),
            "source_id": stem + "_" + rows[0]["effective_date"],
            "effective_date": rows[0]["effective_date"],
        }

    main_file = CORPUS / "legal_knowledge.jsonl"
    original = main_file.read_text(encoding="utf8")
    payload = "".join(
        json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in delta
    )
    checks = read(AUDIT / "checks.json")
    base_hash = checks.get("before_procedure_sha256", checks["output_sha256"])
    base = original.removesuffix(payload)
    if sha(base) != base_hash:
        raise ValueError("历史语料已变化，需重新核对增量")
    combined = base + payload
    full = [KnowledgeChunk.model_validate_json(s) for s in combined.splitlines()]
    if len({r.chunk_id for r in full}) != len(full) or len(
        {(r.title, r.article_no, r.effective_date) for r in full}
    ) != len(full):
        raise ValueError("主键或同版本条号冲突")
    stats = read(CORPUS / "stats.json")
    stats.update(
        total_rows=len(full),
        groups=Counter(
            "指导案例" if r.doc_type == "guiding_case" else r.validity_status + "法条"
            for r in full
        ),
        by_doc_type=Counter(r.doc_type for r in full),
        by_validity=Counter(r.validity_status for r in full),
        by_level=Counter(r.law_level for r in full),
        by_category=Counter(r.category for r in full),
        by_statute=Counter(r.title for r in full if r.doc_type == "statute"),
        full_file_bytes=len(combined.encode()),
        unique_ids=len(full),
        source_url_rows=sum(bool(r.source_url) for r in full),
    )
    checks.update(
        before_procedure_sha256=base_hash,
        procedure_rows=len(delta),
        procedure_sha256=sha(payload),
        output_sha256=sha(combined),
    )
    save(CORPUS / "procedure_402.jsonl", payload)
    save(main_file, combined)
    save(CORPUS / "stats.json", stats)
    save(AUDIT / "sources.json", sources)
    save(AUDIT / "checks.json", checks)
    print(len(load_jsonl(main_file)), stats["groups"], sha(payload))


if __name__ == "__main__":
    main()
