import asyncio
import json
from io import BytesIO

import pymupdf
import pytest
from docx import Document
from fastapi.testclient import TestClient
from openpyxl import Workbook
from pptx import Presentation
from pptx.util import Inches

from backend.api.main import create_app
from backend.core.bailian import BailianClient
from backend.core.config import Settings
from backend.ingestion.chunking import Options, chunk_blocks
from backend.ingestion.loader import VARCHAR_LIMITS
from backend.parsers.knowledge import EXTENSIONS, Block, parse_blocks
from backend.retrieval.service import search_legal_knowledge
from backend.schemas.protocol import SSETraceEvent

ROOT = "/api/admin/kb"
DOCS = ROOT + "/documents"
STREAM = ROOT + "/ingest/stream"
VERIFY = "/api/admin/auth/verify"
HEADER = {"X-Admin-Token": "testing-only"}
NODES = ["parse_document", "chunk_document", "embed_and_upsert"]


def sample(ext: str, word: str) -> bytes:
    output = BytesIO()
    if ext == ".pdf":
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text(
                (36, 72), "第 一 条 " + word + " 专 属 存 证", fontname="china-s"
            )
            return pdf.tobytes()
    if ext == ".docx":
        file = Document()
        file.add_heading("归档", 1)
        file.add_heading("范围", 2)
        file.add_paragraph(word)
        file.add_table(rows=1, cols=1).cell(0, 0).text = "文内表格"
    elif ext == ".xlsx":
        file = Workbook()
        file.active.title = "样本"
        file.active.append(["条款", "序号"])
        file.active.append([word, 0])
        other = file.create_sheet("复核")
        other.append(["结论"])
        other.append(["合格"])
    elif ext == ".pptx":
        file = Presentation()
        slide = file.slides.add_slide(file.slide_layouts[1])
        slide.shapes.title.text = "归档范围"
        slide.placeholders[1].text = word
        slide.shapes.add_table(1, 1, *[Inches(1)] * 4).table.cell(
            0, 0
        ).text = "页内表格"
        slide.notes_slide.notes_text_frame.text = "讲者备注"
        other = file.slides.add_slide(file.slide_layouts[1])
        other.shapes.title.text = "次页"
        other.placeholders[1].text = "第二页正文"
    elif ext == ".txt":
        return f"第一编 总则\n第一章 归档\n第三节 范围\n第一条 {word}\n第二款内容\n第二条 复核".encode(
            "gb18030"
        )
    elif ext == ".md":
        return f"# 归档\n## 范围\n### 原件\n- {word}\n|表格|行|\n|---|---|\n|乙|七|".encode(
            "utf-8-sig"
        )
    else:
        return (
            f"<style>噪音</style><h1>归档</h1><h6>范围</h6><script>噪音</script>"
            f"<p>{word}</p><table><tr><td>表格</td><td>单元格</td></tr></table>"
        ).encode()
    file.save(output)
    return output.getvalue()


@pytest.fixture
def api():
    with TestClient(
        create_app(
            Settings(admin_token=HEADER["X-Admin-Token"], mock_external_services=True)
        )
    ) as client:
        yield client


def frames(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    return [
        SSETraceEvent.model_validate_json(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", VERIFY),
        ("POST", STREAM),
        ("GET", DOCS),
        ("GET", DOCS + "/abc/chunks"),
        ("DELETE", DOCS + "/abc"),
    ],
)
def test_authorization(api, method, path):
    for headers in ({}, {"X-Admin-Token": "wrong"}):
        assert api.request(method, path, headers=headers).status_code == 401
    assert api.post(VERIFY, headers=HEADER).json() == {"verified": True}


@pytest.mark.parametrize("ext", sorted(EXTENSIONS))
def test_ingest_and_delete(api, ext):
    word = "霜楹琥珀星轨"
    api.headers.update(HEADER)
    assert not asyncio.run(search_legal_knowledge(word))
    events = frames(
        api.post(
            STREAM,
            files={"file": ("样本" + ext, sample(ext, word))},
            data={"effective_date": "2026-01-01"},
        )
    )
    assert [(e.node_name, e.event_type) for e in events] == [
        (node, event) for node in NODES for event in ("node_start", "node_end")
    ] + [("", "done")]
    assert all(e.duration_ms >= 0 for e in events[1:6:2])
    assert events[1].payload["format"] == ext[1:]
    assert events[1].payload["total_chars"] > 0 and events[1].payload["block_count"] > 0
    assert events[3].payload["avg_chunk_chars"] > 0
    done = events[-1].payload
    doc_id = done["doc_id"]
    (doc,) = api.get(DOCS).json()
    assert doc["title"] == "样本" and doc["doc_id"] == doc_id
    url = DOCS + "/" + doc_id
    chunks = api.get(url + "/chunks").json()
    assert len(chunks) == doc["chunk_count"] == events[5].payload["upsert_count"]
    assert all(
        c["chunk_id"].startswith("kb_" + doc_id + "_")
        and c["char_count"] == len(c["content"])
        for c in chunks
    )
    first = chunks[0]
    assert word in first["content"]
    if ext == ".xlsx":
        assert first["content"] == f"[工作表: 样本] 条款: {word} | 序号: 0"
        assert chunks[1]["content"] == "[工作表: 复核] 结论: 合格"
    elif ext == ".pptx":
        assert [c["parent_context"] for c in chunks] == ["归档范围", "次页"]
        assert "页内表格" in first["content"] and "讲者备注" in first["content"]
    elif ext == ".txt":
        assert first["parent_context"] == "第一编 总则 / 第一章 归档 / 第三节 范围"
        assert "第二款" in first["content"]
        assert [c["article_no"] for c in chunks] == ["第一条", "第二条"]
        assert doc["chunk_strategy"] == "legal_article"
    elif ext == ".pdf":
        assert first["content"] == f"第一条{word}专属存证"
    else:
        assert first["parent_context"].startswith("归档 / 范围")
        assert "表格" in first["content"] and "噪音" not in first["content"]
        if ext == ".md":
            assert (
                first["parent_context"].endswith(" / 原件") and "- " in first["content"]
            )
    hit = asyncio.run(search_legal_knowledge(word))[0]
    assert hit.chunk_id == first["chunk_id"] and hit.effective_date == "2026-01-01"
    assert api.delete(url).json()["deleted_count"] == len(chunks)
    assert api.get(url + "/chunks").status_code == api.delete(url).status_code == 404
    assert not api.get(DOCS).json() and not asyncio.run(search_legal_knowledge(word))
    assert not api.app.state.kb._files


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("a.md", b""),
        ("a.exe", b"x"),
        ("a.txt", b" \n"),
        ("a.html", b"<script>foo</script>"),
        ("a.pdf", b"bad"),
        ("a.xlsx", b"bad"),
    ],
)
def test_reject_invalid(api, name, data):
    r = api.post(STREAM, files={"file": (name, data)}, headers=HEADER)
    assert r.status_code == 422 and r.json()["detail"]
    assert not api.app.state.kb._files


def test_windows_and_byte_limits():
    text = "原文🔖" * 1700
    opts = Options(title="标题" * 200, chunk_size=5000)
    _, rows = chunk_blocks("a" * 32, [Block(text, "长" * 5000)], opts)
    assert len(rows) > 1 and "".join(r.content for r in rows) == text
    assert all(
        len(v.encode()) <= VARCHAR_LIMITS[k]
        for r in rows
        for k, v in r.model_dump(exclude={"rerank_score"}).items()
    )
    _, rows = chunk_blocks(
        "id", [Block("123456789")], Options(title="t", chunk_size=5, chunk_overlap=2)
    )
    assert [r.content for r in rows] == ["12345", "45678", "789"]
    _, rows = chunk_blocks("id", parse_blocks("a.xlsx", sample(".xlsx", text)), opts)
    assert all(
        r.content.startswith("[工作表: 样本] ") and len(r.content.encode()) <= 4096
        for r in rows[:-1]
    )
    assert (
        "".join(
            r.content.split("条款: ")[1].split(" | ")[0]
            for r in rows
            if "条款: " in r.content
        )
        == text
    )


def test_excel_overlap_keeps_headers():
    prefix = "[工作表: 样本] 条款: "
    options = Options(title="t", chunk_size=len(prefix) + 5, chunk_overlap=2)
    _, rows = chunk_blocks(
        "id", parse_blocks("a.xlsx", sample(".xlsx", "123456789")), options
    )
    assert [row.content for row in rows[:3]] == [
        prefix + part for part in ("12345", "45678", "789")
    ]


def test_embedding_batches_and_scoped_delete(api, monkeypatch):
    sizes = []

    class Embeddings:
        async def aembed_documents(self, texts):
            sizes.append(len(texts))
            return [[0.01] * 1024 for _ in texts]

    monkeypatch.setattr(BailianClient, "embeddings", Embeddings())
    api.headers.update(HEADER)
    ids = []
    for count in (21, 1):
        data = {"chunk_size": 5, "chunk_strategy": "sliding_window"}
        response = api.post(
            STREAM, files={"file": ("same.txt", b"abcde" * count)}, data=data
        )
        ids.append(frames(response)[-1].payload["doc_id"])
    assert sizes == [10, 10, 1, 1]
    assert ids[0] != ids[1]
    assert api.delete(DOCS + "/" + ids[0]).json()["deleted_count"] == 21
    assert api.get(DOCS + "/" + ids[1] + "/chunks").json()[0]["content"] == "abcde"
    assert api.delete(DOCS + "/" + ids[1]).status_code == 200


def test_case_points_and_filter(api):
    text = "指导案例18号\n裁判要点\n一、霜楹琥珀星轨\n二、复核"
    data = {"doc_type": "guiding_case", "validity_status": "已废止"}
    done = frames(
        api.post(
            STREAM, headers=HEADER, files={"file": ("a.txt", text.encode())}, data=data
        )
    )[-1].payload
    assert done["chunk_strategy"] == "legal_article"
    word = "霜楹琥珀星轨"
    assert not asyncio.run(search_legal_knowledge(word))
    hit = asyncio.run(search_legal_knowledge(word, only_effective=False))[0]
    assert hit.article_no == "裁判要点一、" and hit.doc_type == "guiding_case"
    assert api.delete(DOCS + "/" + done["doc_id"], headers=HEADER).status_code == 200


def test_rollback_after_failed_write(api, monkeypatch):
    store = api.app.state.kb
    write = store.write

    async def fail(*args):
        await write(*args)
        raise RuntimeError("sensitive")

    monkeypatch.setattr(store, "write", fail)
    events = frames(
        api.post(STREAM, headers=HEADER, files={"file": ("a.txt", b"uniqueabcd")})
    )
    assert events[-1].event_type == "error" and "sensitive" not in json.dumps(
        events[-1].payload
    )
    assert not store._files and not store._documents and not store._chunks
    assert not asyncio.run(search_legal_knowledge("uniqueabcd"))


def test_invalid_settings_and_guard(api):
    response = api.post(
        STREAM,
        headers=HEADER,
        files={"file": ("a.txt", b"abc")},
        data={"chunk_size": 5, "chunk_overlap": 5},
    )
    assert response.status_code == 422
    with pytest.raises(ValueError, match="拒绝"):
        asyncio.run(api.app.state.kb.remove("a" * 32, "txt", ["statute_labor_047"]))
