"""Инициализация логирования с ротацией по размеру файла."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from ..core import paths as _paths
from ..core.config import AppSettings, get_settings

_NOISY_LOGGERS = (
    "httpx",
    "httpcore",
    "openai",
    "urllib3",
    "requests",
    "youtube_transcript_api",
    "feedparser",
    "charset_normalizer",
    "PIL",
)


def setup_logging(
    level: str | None = None, logs_dir: Path | None = None, settings: AppSettings | None = None
) -> logging.Logger:
    settings = settings or get_settings()
    level = level or settings.log_level or settings.logging.level or "INFO"
    level_int = getattr(logging, str(level).upper(), logging.INFO)

    if logs_dir is None:
        logs_dir_cfg = settings.logging.dir
        p = Path(logs_dir_cfg)
        logs_dir = p if p.is_absolute() else _paths.project_root() / p
    logs_dir = Path(logs_dir)
    logs_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    # Дедуп: не добавлять handlers повторно
    already = any(
        isinstance(h, RotatingFileHandler) and getattr(h, "_kf_marker", False)
        for h in root.handlers
    )
    if not already:
        root.setLevel(level_int)

        fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")

        file_handler = RotatingFileHandler(
            logs_dir / "app.log",
            maxBytes=int(settings.logging.max_bytes),
            backupCount=int(settings.logging.backup_count),
            encoding="utf-8",
        )
        file_handler.setLevel(level_int)
        file_handler.setFormatter(fmt)
        setattr(file_handler, "_kf_marker", True)
        root.addHandler(file_handler)

        console = logging.StreamHandler()
        console.setLevel(max(level_int, logging.WARNING))
        console.setFormatter(fmt)
        root.addHandler(console)

    for noisy in _NOISY_LOGGERS:
        logging.getLogger(noisy).setLevel(max(level_int, logging.WARNING))

    return logging.getLogger("knowledge_factory")


__all__ = ["setup_logging"]
