"""Настройки приложения (Pydantic Settings + YAML + env)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import paths as _paths


class LlmSettings(BaseModel):
    base_url: str = "https://openrouter.ai/api/v1"
    chat_model: str = "google/gemini-2.0-flash-001"
    fallback_models: list[str] = Field(default_factory=list)
    chat_timeout_s: int = 60
    max_retries: int = 5
    retry_backoff_s: float = 2.0
    rpm_limit: int = 30


class ProcessingSettings(BaseModel):
    batch_size: int = 20
    max_workers: int = 1
    scan_window: int = Field(default=30, gt=0)
    max_videos_per_channel: int = 5
    max_channels_per_run: int | None = 20
    dry_run_videos: int = 10
    yt_dlp_sleep_requests_s: float = 2.0


class TranscriptionSettings(BaseModel):
    fallback_to_whisper: bool = False
    whisper_max_duration_min: int = Field(default=30, gt=0)
    fallback: str = "skip"
    languages: list[str] = ["en", "ru"]


class AnnotationSettings(BaseModel):
    head_pct: float = Field(default=0.5, ge=0, le=1)
    tail_pct: float = Field(default=0.25, ge=0, le=1)
    min_chars: int = Field(default=4000, ge=0)
    max_chars: int = Field(default=15000, gt=0)


class TelegramSettings(BaseModel):
    bot_token: str = ""
    channel_id: str = ""
    admin_chat_id: str = ""


class RssSettings(BaseModel):
    enabled: bool = False


class SourcesSettings(BaseModel):
    rss_enabled: bool | None = None
    channels_file: str = "config/sources.yaml"
    manual_urls_file: str = "config/manual_urls.txt"
    topics_file: str = "config/topics.yaml"
    prompts_dir: str = "config/prompts"


class CookiesSettings(BaseModel):
    file: str = "config.local/cookies.txt"
    default_browser: str = "vivaldi"


class LoggingSettings(BaseModel):
    level: str = "INFO"
    dir: str = "logs/app"
    max_bytes: int = 10 * 1024 * 1024
    backup_count: int = 7


class PathsSettings(BaseModel):
    transcripts_dir: str = "data/transcripts"
    digests_dir: str = "data/digests"
    state_dir: str = "data/state"


class SourcesYaml(BaseModel):
    youtube_channels: list[str] = Field(default_factory=list)
    rss_feeds: list[str] = Field(default_factory=list)


class Topic(BaseModel):
    name: str
    description: str


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(data, dict):
            return data
        return {}
    except Exception:
        return {}


class AppSettings(BaseSettings):
    """Основные настройки приложения.

    Источники (по приоритету):
    1. Переменные окружения с alias: OPENROUTER_API_KEY, HTTPS_PROXY, HTTP_PROXY, LOG_LEVEL.
    2. config.local/.env (если есть).
    3. config/settings.yaml (загружается вручную и мержится, см. _load_from_yaml).
    4. Дефолты класса (вложенные модели = Model() напрямую, чтобы pydantic-settings не пытался
       парсить вложенные поля из TRANSCRIPTION/LLM env — баг pydantic-settings с пустой строкой).
    """

    model_config = SettingsConfigDict(
        env_prefix="KF_",
        env_nested_delimiter=None,
        env_file=str(_paths.get_home(create=False) / "config.local" / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        validate_assignment=True,
    )

    # Секрет: отдельный alias для совместимости (env-переменная без префикса KF_).
    openrouter_api_key: str = Field(default="", validation_alias="OPENROUTER_API_KEY")

    # Вложенные модели через прямой default(), не Field(default_factory=...),
    # чтобы pydantic-settings не пытался парсить env LLM=/TRANSCRIPTION= как JSON.
    telegram_bot_token: str = Field(default="", validation_alias="TELEGRAM_BOT_TOKEN")
    telegram_channel_id: str = Field(default="", validation_alias="TELEGRAM_CHANNEL_ID")
    telegram: TelegramSettings = TelegramSettings()
    annotation: AnnotationSettings = AnnotationSettings()
    rss: RssSettings = RssSettings()
    llm: LlmSettings = LlmSettings()
    processing: ProcessingSettings = ProcessingSettings()
    transcription: TranscriptionSettings = TranscriptionSettings()
    sources: SourcesSettings = SourcesSettings()
    cookies: CookiesSettings = CookiesSettings()
    logging: LoggingSettings = LoggingSettings()
    paths: PathsSettings = PathsSettings()

    https_proxy: str | None = Field(default=None, validation_alias="HTTPS_PROXY")
    http_proxy: str | None = Field(default=None, validation_alias="HTTP_PROXY")
    log_level: str | None = Field(default=None, validation_alias="LOG_LEVEL")

    def require_openrouter_key(self) -> str:
        """Возвращает ключ или бросает понятную ошибку."""
        key = (self.openrouter_api_key or "").strip()
        if not key:
            raise RuntimeError(
                "OPENROUTER_API_KEY не найден. Установи его в config.local/.env "
                "или через переменную окружения. См. config.local/.env.example."
            )
        return key

    # --- Загрузка файлов источников ---

    def load_sources_yaml(self) -> SourcesYaml:
        file = _paths.project_root() / self.sources.channels_file
        raw = _load_yaml(file)
        return SourcesYaml.model_validate(raw)

    def load_topics(self) -> list[Topic]:
        file = _paths.project_root() / self.sources.topics_file
        raw = _load_yaml(file)
        topics_raw = raw.get("topics") or []
        topics: list[Topic] = []
        for item in topics_raw:
            if isinstance(item, dict) and "name" in item:
                topics.append(
                    Topic(name=str(item["name"]), description=str(item.get("description") or ""))
                )
        return topics

    def load_manual_urls(self) -> list[str]:
        file = _paths.project_root() / self.sources.manual_urls_file
        if not file.exists():
            return []
        urls: list[str] = []
        for line in file.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            urls.append(s)
        return urls


def _load_from_yaml() -> dict[str, Any]:
    """Читаем settings.yaml и возвращаем словарь (валидированный поверх дефолтов).

    env_nested_delimiter=None — pydantic-settings сам не умеет парсить KF_LLM__BASE_URL.
    Поэтому YAML загружаем явно, как dict, и передаём в model_validate.
    """
    raw = _load_yaml(_paths.settings_file())
    if not isinstance(raw, dict):
        return {}
    return raw


@lru_cache(maxsize=1)
def get_settings() -> AppSettings:
    _paths.ensure_all_dirs()
    yaml_values = _load_from_yaml()
    return AppSettings.model_validate(yaml_values)


__all__ = [
    "AppSettings",
    "CookiesSettings",
    "LlmSettings",
    "LoggingSettings",
    "PathsSettings",
    "ProcessingSettings",
    "SourcesSettings",
    "SourcesYaml",
    "Topic",
    "TranscriptionSettings",
    "get_settings",
]
