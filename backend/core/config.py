"""从进程环境读取配置，也可向 Settings 显式传入 _env_file。"""

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    mock_external_services: bool = True
    mock_corpus_path: Path | None = None
    cors_origins: list[str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://192.168.4.6:5173",
        "http://192.168.91.222:5173",
    ]
    health_timeout_seconds: float = Field(default=3, gt=0, allow_inf_nan=False)

    dashscope_api_key: SecretStr = SecretStr("")
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/compatible-api/v1"
    dashscope_timeout_seconds: float = Field(default=30, gt=0, allow_inf_nan=False)
    fast_llm: Literal["qwen-flash"] = "qwen-flash"
    reasoning_llm: Literal["qwen-plus"] = "qwen-plus"
    embedding_model: Literal["text-embedding-v4"] = "text-embedding-v4"
    rerank_model: Literal["qwen3-rerank"] = "qwen3-rerank"

    milvus_uri: str = "http://192.168.91.222:19530"
    milvus_token: SecretStr = SecretStr("")
    milvus_db: str = "default"
    milvus_collection: str = "lexguard_knowledge"
    mongodb_uri: SecretStr = SecretStr("mongodb://192.168.91.222:27017")
    mongodb_db: str = "lexguard_db"

    minio_endpoint: str = "192.168.91.222:9000"
    minio_access_key: SecretStr = SecretStr("")
    minio_secret_key: SecretStr = SecretStr("")
    minio_secure: bool = False
    minio_bucket: str = "lexguard-contracts"

    langfuse_base_url: str = "http://192.168.91.222:3000"
    langfuse_public_key: str = ""
    langfuse_secret_key: SecretStr = SecretStr("")
    langfuse_tracing_enabled: bool = True

    @field_validator("minio_endpoint")
    @classmethod
    def normalize_endpoint(cls, value: str) -> str:
        value = value.strip()
        url = urlsplit(value if "://" in value else f"http://{value}")
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or url.path not in ("", "/")
            or url.query
            or url.fragment
            or url.port == 0
        ):
            raise ValueError("MINIO_ENDPOINT 应为主机和端口")
        return url.netloc

    @property
    def langfuse_enabled(self) -> bool:
        return bool(
            not self.mock_external_services
            and self.langfuse_tracing_enabled
            and self.langfuse_public_key.strip()
            and self.langfuse_secret_key.get_secret_value().strip()
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
