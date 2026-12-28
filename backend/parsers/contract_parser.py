"""按文档顺序提取合同正文，保留原条文与可独立归档的对象键。"""

import asyncio
import re
from datetime import timedelta
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import pymupdf
from docx import Document
from docx.table import Table
from minio import Minio
from minio.error import S3Error
from pydantic import BaseModel

from backend.core.clients import StorageClients
from backend.core.config import get_settings

CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
ARTICLE = re.compile(
    r"(?m)^[ \t　]*(第[ \t　]*[零〇一二三四五六七八九十百千万两\d]+[ \t　]*条(?:之[一二三四五六七八九十\d]+)?)"
)
_pdf_lock = Lock()


class ContractClause(BaseModel):
    clause_id: str
    clause_title: str
    original_text: str


class ParsedContract(BaseModel):
    text: str
    clauses: list[ContractClause]


class StoredContract(BaseModel):
    minio_key: str
    minio_url: str


def _validate(filename: str, data: bytes) -> str:
    extension = Path(filename).suffix.lower()
    if extension not in CONTENT_TYPES or not data:
        raise ValueError("请提供非空的 DOCX 或 PDF 合同")
    if len(data) > 32 * 1024**2:
        raise ValueError("合同原件超过 32 MiB")
    if extension == ".pdf" and b"%PDF-" not in data[:1024]:
        raise ValueError("PDF 文件头无效")
    if extension == ".docx":
        try:
            with ZipFile(BytesIO(data)) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise ValueError("DOCX 正文缺失")
                if sum(entry.file_size for entry in archive.infolist()) > 128 * 1024**2:
                    raise ValueError("DOCX 解压体积超过 128 MiB")
        except BadZipFile as exc:
            raise ValueError("DOCX 文件损坏") from exc
    return extension


def _docx_text(data: bytes) -> str:
    lines = []
    for block in Document(BytesIO(data)).iter_inner_content():
        if isinstance(block, Table):
            for row in block.rows:
                lines.append("\t".join(cell.text for cell in row.cells))
        else:
            lines.append(block.text)
    return "\n".join(lines)


def _pdf_text(data: bytes) -> str:
    # MuPDF 的文档对象不可并发跨线程使用。
    with _pdf_lock, pymupdf.open(stream=data, filetype="pdf") as pdf:
        if pdf.needs_pass:
            raise ValueError("请先解除 PDF 密码保护")
        return "\n".join(page.get_text("text", sort=True) for page in pdf)


def split_clauses(text: str) -> list[ContractClause]:
    """仅行首条号开启新条款，款、项、正文中的其他条号仍归所属条。"""
    matches = list(ARTICLE.finditer(text))
    clauses = []
    if matches:
        for index, match in enumerate(matches):
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            original = text[match.start() : end].strip()
            clauses.append(
                ContractClause(
                    clause_id=f"clause_{index + 1:04d}",
                    clause_title=original.splitlines()[0][:80],
                    original_text=original,
                )
            )
    else:
        for paragraph in text.splitlines():
            if re.search(r"[\u4e00-\u9fffA-Za-z0-9]", paragraph):
                number = len(clauses) + 1
                clauses.append(
                    ContractClause(
                        clause_id=f"clause_{number:04d}",
                        clause_title=f"第{number}段",
                        original_text=paragraph.strip(),
                    )
                )
    return clauses


def _parse(filename: str, data: bytes) -> ParsedContract:
    extension = _validate(filename, data)
    text = _docx_text(data) if extension == ".docx" else _pdf_text(data)
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    clauses = split_clauses(text)
    if not clauses:
        raise ValueError("未提取到有效正文，扫描件请先完成 OCR")
    return ParsedContract(text=text, clauses=clauses)


async def parse_contract(filename: str, data: bytes) -> ParsedContract:
    return await asyncio.to_thread(_parse, filename, data)


def _upload(client: Minio, bucket: str, key: str, data: bytes, extension: str) -> str:
    if not client.bucket_exists(bucket):
        try:
            client.make_bucket(bucket)
        except S3Error as exc:
            if exc.code != "BucketAlreadyOwnedByYou":
                raise
    # 先签名，避免生成访问标识失败时留下孤立对象。
    url = client.presigned_get_object(bucket, key, expires=timedelta(minutes=30))
    client.put_object(
        bucket, key, BytesIO(data), len(data), content_type=CONTENT_TYPES[extension]
    )
    return url


async def upload_contract(
    filename: str, data: bytes, storage: StorageClients | None = None
) -> StoredContract:
    """可传入应用的共享连接。离线原件保存在进程退出时清理的临时目录。"""
    extension = await asyncio.to_thread(_validate, filename, data)
    key = f"contracts/{uuid4().hex}{extension}"
    config = storage.settings if storage else get_settings()
    if config.mock_external_services:
        path = Path(_mock_directory().name) / key
        await asyncio.to_thread(path.write_bytes, data)
        url = path.as_uri()
    else:
        clients = storage or StorageClients(config)
        try:
            url = await asyncio.to_thread(
                _upload, clients.minio, config.minio_bucket, key, data, extension
            )
        finally:
            if storage is None:
                await clients.close()
    return StoredContract(minio_key=key, minio_url=url)


@lru_cache(maxsize=1)
def _mock_directory() -> TemporaryDirectory:
    directory = TemporaryDirectory(prefix="lexguard-")
    (Path(directory.name) / "contracts").mkdir()
    return directory
