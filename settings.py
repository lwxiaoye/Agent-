"""Validated application settings loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit


class SettingsError(ValueError):
    """Raised when application configuration is invalid."""


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise SettingsError(f"{name} must be an integer") from exc
    if value <= 0:
        raise SettingsError(f"{name} must be greater than zero")
    return value


def _boolean(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise SettingsError(f"{name} must be true or false")


@dataclass(frozen=True, repr=False)
class Settings:
    app_env: str
    app_host: str
    app_port: int
    app_data_dir: Path
    database_path: Path
    database_url: str
    database_pool_min_size: int
    database_pool_max_size: int
    flask_secret_key: str
    flask_debug: bool
    max_message_chars: int
    max_request_bytes: int
    deepseek_api_key: str
    deepseek_base_url: str
    deepseek_model: str
    http_timeout: int
    http_max_retries: int
    chroma_mode: str
    chroma_host: str
    chroma_port: int
    chroma_ssl: bool
    chroma_collection: str
    embedding_model: str
    embedding_revision: str
    embedding_batch_size: int
    retrieval_top_k: int
    retrieval_min_score: float
    web_search_enabled: bool
    web_search_provider: str
    tavily_api_key: str
    web_search_timeout: int
    web_search_max_results: int

    @classmethod
    def from_env(cls, *, load_file: bool = True) -> "Settings":
        if load_file:
            try:
                from dotenv import load_dotenv
            except ImportError:
                pass
            else:
                load_dotenv()

        data_dir = Path(os.getenv("APP_DATA_DIR", "data")).expanduser()
        api_key = os.getenv("DEEPSEEK_API_KEY", os.getenv("OPENAI_API_KEY", ""))
        base_url = os.getenv(
            "DEEPSEEK_BASE_URL",
            os.getenv("OPENAI_BASE_URL", "https://api.deepseek.com"),
        ).rstrip("/")
        model = os.getenv(
            "DEEPSEEK_MODEL",
            os.getenv("OPENAI_MODEL", "deepseek-v4-flash"),
        )
        try:
            min_score = float(os.getenv("RETRIEVAL_MIN_SCORE", "0.45"))
        except ValueError as exc:
            raise SettingsError("RETRIEVAL_MIN_SCORE must be a number") from exc
        if not 0 <= min_score <= 1:
            raise SettingsError("RETRIEVAL_MIN_SCORE must be between 0 and 1")

        return cls(
            app_env=os.getenv("APP_ENV", "development").strip().lower(),
            app_host=os.getenv("APP_HOST", "127.0.0.1"),
            app_port=_positive_int("APP_PORT", int(os.getenv("FLASK_PORT", "5000"))),
            app_data_dir=data_dir,
            database_path=Path(
                os.getenv("DATABASE_PATH", str(data_dir / "conversations.sqlite3"))
            ).expanduser(),
            database_url=os.getenv(
                "DATABASE_URL", "postgresql://agent:agent@127.0.0.1:5432/agent"
            ),
            database_pool_min_size=_positive_int("DATABASE_POOL_MIN_SIZE", 1),
            database_pool_max_size=_positive_int("DATABASE_POOL_MAX_SIZE", 10),
            flask_secret_key=os.getenv("FLASK_SECRET_KEY", ""),
            flask_debug=_boolean("FLASK_DEBUG", False),
            max_message_chars=_positive_int("MAX_MESSAGE_CHARS", 4000),
            max_request_bytes=_positive_int("MAX_REQUEST_BYTES", 32768),
            deepseek_api_key=api_key,
            deepseek_base_url=base_url,
            deepseek_model=model,
            http_timeout=_positive_int("HTTP_TIMEOUT", 30),
            http_max_retries=_positive_int("HTTP_MAX_RETRIES", 3),
            chroma_mode=os.getenv("CHROMA_MODE", "persistent").strip().lower(),
            chroma_host=os.getenv("CHROMA_HOST", "127.0.0.1"),
            chroma_port=_positive_int("CHROMA_PORT", 8000),
            chroma_ssl=_boolean("CHROMA_SSL", False),
            chroma_collection=os.getenv("CHROMA_COLLECTION", "customer_support_zh_cn"),
            embedding_model=os.getenv(
                "EMBEDDING_MODEL", "BAAI/bge-small-zh-v1.5"
            ),
            embedding_revision=os.getenv("EMBEDDING_REVISION", "main"),
            embedding_batch_size=_positive_int("EMBEDDING_BATCH_SIZE", 32),
            retrieval_top_k=_positive_int("RETRIEVAL_TOP_K", 5),
            retrieval_min_score=min_score,
            web_search_enabled=_boolean("WEB_SEARCH_ENABLED", False),
            web_search_provider=os.getenv("WEB_SEARCH_PROVIDER", "tavily").strip().lower(),
            tavily_api_key=os.getenv("TAVILY_API_KEY", ""),
            web_search_timeout=_positive_int("WEB_SEARCH_TIMEOUT", 10),
            web_search_max_results=_positive_int("WEB_SEARCH_MAX_RESULTS", 3),
        )

    def validate(self) -> "Settings":
        if self.app_env not in {"development", "test", "production"}:
            raise SettingsError("APP_ENV must be development, test, or production")
        if self.app_env == "production" and len(self.flask_secret_key) < 16:
            raise SettingsError(
                "FLASK_SECRET_KEY must contain at least 16 characters in production"
            )
        if (
            isinstance(self.database_pool_min_size, bool)
            or not isinstance(self.database_pool_min_size, int)
            or self.database_pool_min_size <= 0
        ):
            raise SettingsError("DATABASE_POOL_MIN_SIZE must be a positive integer")
        if (
            isinstance(self.database_pool_max_size, bool)
            or not isinstance(self.database_pool_max_size, int)
            or self.database_pool_max_size <= 0
        ):
            raise SettingsError("DATABASE_POOL_MAX_SIZE must be a positive integer")
        if self.database_pool_min_size > self.database_pool_max_size:
            raise SettingsError(
                "DATABASE_POOL_MIN_SIZE must not exceed DATABASE_POOL_MAX_SIZE"
            )
        if self.app_env == "production":
            try:
                database = urlsplit(self.database_url)
                port = database.port
            except ValueError as exc:
                raise SettingsError("DATABASE_URL must be a valid PostgreSQL URL") from exc
            database_name = database.path.removeprefix("/")
            if (
                database.scheme != "postgresql"
                or not database.hostname
                or not database_name
                or database.fragment
                or any(character.isspace() for character in self.database_url)
                or (port is not None and port <= 0)
            ):
                raise SettingsError(
                    "DATABASE_URL must be a valid postgresql:// URL in production"
                )
        if not self.deepseek_base_url.startswith(("https://", "http://")):
            raise SettingsError("DEEPSEEK_BASE_URL must be an HTTP(S) URL")
        if not self.deepseek_model.strip():
            raise SettingsError("DEEPSEEK_MODEL must not be empty")
        if self.chroma_mode not in {"persistent", "http"}:
            raise SettingsError("CHROMA_MODE must be persistent or http")
        if self.web_search_provider != "tavily":
            raise SettingsError("WEB_SEARCH_PROVIDER must be tavily")
        if self.web_search_enabled and not self.tavily_api_key:
            raise SettingsError("TAVILY_API_KEY is required when web search is enabled")
        if self.web_search_max_results > 3:
            raise SettingsError("WEB_SEARCH_MAX_RESULTS must be between 1 and 3")
        return self

    def with_paths_resolved(self, root: Path) -> "Settings":
        data_dir = self.app_data_dir
        database_path = self.database_path
        if not data_dir.is_absolute():
            data_dir = root / data_dir
        if not database_path.is_absolute():
            database_path = root / database_path
        return replace(self, app_data_dir=data_dir, database_path=database_path)

    def __repr__(self) -> str:
        database_url = self.database_url
        parsed = urlsplit(database_url)
        if parsed.password is not None:
            username = parsed.username or ""
            host = parsed.hostname or ""
            if parsed.port is not None:
                host = f"{host}:{parsed.port}"
            database_url = urlunsplit(
                (
                    parsed.scheme,
                    f"{username}:***@{host}",
                    parsed.path,
                    parsed.query,
                    parsed.fragment,
                )
            )
        safe = {
            **self.__dict__,
            "database_url": database_url,
            "deepseek_api_key": "***" if self.deepseek_api_key else "",
            "tavily_api_key": "***" if self.tavily_api_key else "",
        }
        values = ", ".join(f"{key}={value!r}" for key, value in safe.items())
        return f"Settings({values})"
