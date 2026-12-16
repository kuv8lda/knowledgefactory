"""Извлечение cookies через yt-dlp --cookies-from-browser (без Playwright)."""

from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from ..core import paths as _paths
from ..core.config import AppSettings, get_settings

logger = logging.getLogger(__name__)


def extract_cookies(
    browser: str | None = None,
    output: Path | None = None,
    settings: AppSettings | None = None,
) -> Path:
    """Извлекает cookies из браузера через yt-dlp.

    На VPS обычно не работает (нет GUI-браузера) — там используется готовый
    файл cookies, скопированный вручную.

    Args:
        browser: Имя браузера для yt-dlp --cookies-from-browser (vivaldi, chrome, chromium, firefox, edge...).
                 По умолчанию берётся из settings.cookies.default_browser.
        output:  Куда записать cookies-файл. По умолчанию settings.cookies.file
                 (config.local/cookies.txt — секрет, не в git).
        settings: AppSettings instance (опционально).

    Returns:
        Path к записанному cookies-файлу (может быть пустым, если вызов не удался).
    """
    settings = settings or get_settings()
    browser = browser or settings.cookies.default_browser or "vivaldi"

    if output is None:
        out_raw = settings.cookies.file
        out_path = Path(out_raw)
        if not out_path.is_absolute():
            out_path = _paths.project_root() / out_path
        output = out_path

    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)

    exe = shutil.which("yt-dlp") or "yt-dlp"
    cmd = [
        exe,
        "--cookies-from-browser",
        browser,
        "--cookies",
        str(output),
        "--skip-download",
        "--no-warnings",
        "https://www.youtube.com/robots.txt",
    ]
    logger.info("Извлекаем cookies через yt-dlp: browser=%s → %s", browser, output)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if p.returncode != 0:
            logger.warning(
                "yt-dlp cookies вернулся с кодом %s. stderr (2000): %s",
                p.returncode,
                (p.stderr or "")[:2000],
            )
    except subprocess.TimeoutExpired:
        logger.warning("yt-dlp extract_cookies timeout 120s")
    except Exception as e:
        logger.warning("extract_cookies ошибка: %s", e)
    return output


__all__ = ["extract_cookies"]
