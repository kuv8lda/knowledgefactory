"""Единые пути и директории приложения."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

DEFAULT_HOME_ENV = "KNOWLEDGE_FACTORY_HOME"


def get_home(*, create: bool = True) -> Path:
    """Корень приложения.

    Приоритет:
    1. Переменная окружения KNOWLEDGE_FACTORY_HOME.
    2. Корень репозитория (где лежит pyproject.toml) относительно этого файла.
    """
    env_val = os.getenv(DEFAULT_HOME_ENV, "").strip()
    if env_val:
        home = Path(env_val).expanduser().resolve()
        if create:
            home.mkdir(parents=True, exist_ok=True)
        return home

    home = Path(__file__).resolve().parents[3]
    if not (home / "pyproject.toml").exists():
        cwd = Path.cwd()
        if (cwd / "pyproject.toml").exists():
            home = cwd.resolve()
    return home.resolve()


@lru_cache(maxsize=1)
def project_root() -> Path:
    return get_home()


def config_dir() -> Path:
    return project_root() / "config"


def config_local_dir() -> Path:
    return project_root() / "config.local"


def prompts_dir() -> Path:
    return config_dir() / "prompts"


def data_dir() -> Path:
    return project_root() / "data"


def transcripts_dir() -> Path:
    return data_dir() / "transcripts"


def digests_dir() -> Path:
    return data_dir() / "digests"


def state_dir() -> Path:
    return data_dir() / "state"


def cache_dir() -> Path:
    return data_dir() / "cache"


def logs_dir() -> Path:
    return project_root() / "logs"


def app_logs_dir() -> Path:
    return logs_dir() / "app"


def sources_file() -> Path:
    return config_dir() / "sources.yaml"


def topics_file() -> Path:
    return config_dir() / "topics.yaml"


def settings_file() -> Path:
    return config_dir() / "settings.yaml"


def manual_urls_file() -> Path:
    return config_dir() / "manual_urls.txt"


def cookies_file() -> Path:
    """Cookies — секрет, лежит в config.local/ (не в git)."""
    return config_local_dir() / "cookies.txt"


def processed_urls_file() -> Path:
    return state_dir() / "processed_urls.jsonl"


def no_subtitles_file() -> Path:
    return state_dir() / "no_subtitles.jsonl"


def no_subtitles_txt_export() -> Path:
    return state_dir() / "no_subtitles.txt"


def learned_tags_file() -> Path:
    return state_dir() / "learned_tags.yaml"


def env_file() -> Path:
    return config_local_dir() / ".env"


def ensure_all_dirs() -> None:
    for p in (
        config_dir(),
        config_local_dir(),
        prompts_dir(),
        transcripts_dir(),
        digests_dir(),
        state_dir(),
        cache_dir(),
        app_logs_dir(),
    ):
        p.mkdir(parents=True, exist_ok=True)
