"""Публикация: data/digests/YYYY-MM-DD.md + index.md с мерджем по URL.

Вариант А (Навигатор):
- Записывает processed_urls + learned_tags.
- В дайджесте: annotation + теги.
- save_knowledge / knowledge_base — удалено.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from ..core import paths as _paths
from .tag import AnnotatedVideo

logger = logging.getLogger(__name__)

_URL_LINE_RE = re.compile(r"^- `(https?://[^`]+)`\s*$")
_URL_IN_BACKTICKS_RE = re.compile(r"- `(https?://[^`]+)`")


@dataclass(slots=True)
class DigestEntry:
    url: str
    channel_name: str
    duration_min: int | None
    published_at: date | None
    annotation: str
    tags: list[str]
    title: str = ""
    # Для сортировки: ISO-строка даты (YYYY-MM-DD) или пусто
    published_date_iso: str = ""

    @property
    def published_display(self) -> str:
        if self.published_date_iso:
            return self.published_date_iso
        return ""


def _fmt_duration(duration_s: int | None) -> str:
    if duration_s is None:
        return ""
    try:
        s = int(duration_s)
    except Exception:
        return ""
    if s <= 0:
        return ""
    minutes = s // 60
    if minutes < 60:
        return f"{minutes} мин"
    hours = minutes // 60
    rest = minutes % 60
    if rest == 0:
        return f"{hours} ч"
    return f"{hours} ч {rest} мин"


def _entry_to_block(e: DigestEntry) -> str:
    line1 = f"- `{e.url}`"
    title_line = ""
    title = (e.title or "").strip()
    if title:
        title_line = "  **" + title.replace("\n", " ") + "**"
    meta_parts: list[str] = []
    if e.channel_name:
        meta_parts.append(e.channel_name)
    dur = _fmt_duration(e.duration_min if e.duration_min is None else e.duration_min * 60)
    if dur:
        meta_parts.append(dur)
    if e.published_display:
        meta_parts.append(e.published_display)
    line2 = "  " + " · ".join(meta_parts) if meta_parts else "  (нет метаданных)"
    line3 = "  " + (e.annotation or "").strip().replace("\n", " ")
    tags_line = ""
    if e.tags:
        tags_line = "  Теги: " + ", ".join(f"`{t}`" for t in e.tags)
    blocks = [line1]
    if title_line:
        blocks.append(title_line)
    blocks.append(line2)
    blocks.append(line3)
    if tags_line:
        blocks.append(tags_line)
    return "\n".join(blocks)


def _parse_digest(path: Path) -> list[DigestEntry]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    entries: list[DigestEntry] = []
    current: DigestEntry | None = None
    annotation_lines: list[str] = []
    title_parsed = False
    meta_parsed = False
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        m = _URL_LINE_RE.match(line)
        if m:
            if current is not None:
                current.annotation = "\n".join(annotation_lines).strip()
                entries.append(current)
            url = m.group(1)
            current = DigestEntry(
                url=url,
                channel_name="",
                duration_min=None,
                published_at=None,
                annotation="",
                tags=[],
                title="",
            )
            annotation_lines = []
            title_parsed = False
            meta_parsed = False
            continue
        if current is None:
            continue
        indented = line.startswith("  ")
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("Теги:"):
            raw = stripped[len("Теги:") :].strip()
            tags = re.findall(r"`([^`]+)`", raw)
            current.tags = [t.strip() for t in tags if t.strip()]
            continue
        if indented and not title_parsed and stripped.startswith("**") and stripped.endswith("**"):
            current.title = stripped.strip("*").strip()
            title_parsed = True
            continue
        # Первая строка метаданных встречается максимум один раз — после неё уже не пытаемся
        # переинтерпретировать обычные строки аннотации как метаданные.
        if indented and not meta_parsed:
            title_parsed = True  # заголовка не было — не ждём его после метаданных
            meta_parsed = True
            if stripped == "(нет метаданных)":
                continue
            parts = [p.strip() for p in stripped.split("·")]
            meta_parts: list[str] = []
            for p in parts:
                if not p:
                    continue
                if re.match(r"^\d{4}-\d{2}-\d{2}$", p):
                    try:
                        d = datetime.strptime(p, "%Y-%m-%d").date()
                        current.published_at = d
                        current.published_date_iso = p
                    except Exception:
                        current.published_date_iso = p
                    continue
                if "мин" in p or "ч" in p:
                    try:
                        if "ч" in p:
                            hm = re.match(r"(\d+)\s*ч(?:\s+(\d+)\s*мин)?", p)
                            if hm:
                                h = int(hm.group(1))
                                mnt = int(hm.group(2) or 0)
                                current.duration_min = h * 60 + mnt
                        else:
                            minute_match = re.match(r"(\d+)\s*мин", p)
                            if minute_match:
                                current.duration_min = int(minute_match.group(1))
                    except Exception:
                        pass
                    continue
                meta_parts.append(p)
            current.channel_name = meta_parts[0] if meta_parts else current.channel_name
            continue
        if indented:
            annotation_lines.append(stripped)
    if current is not None:
        current.annotation = "\n".join(annotation_lines).strip()
        entries.append(current)
    return entries


def _to_date_iso(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.astimezone(UTC).date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        if re.match(r"^\d{4}-\d{2}-\d{2}", value):
            return value[:10]
    return ""


def annotated_to_digest_entry(
    *,
    url: str,
    channel_name: str,
    duration_s: int | None,
    published_at: object,
    annotation: str,
    tags: list[str],
    title: str = "",
) -> DigestEntry:
    date_iso = _to_date_iso(published_at)
    published_date: date | None = None
    if date_iso:
        try:
            published_date = date.fromisoformat(date_iso)
        except Exception:
            published_date = None
    duration_min: int | None = None
    if duration_s is not None:
        try:
            duration_min = max(0, int(duration_s) // 60)
        except Exception:
            duration_min = None
    return DigestEntry(
        url=url,
        channel_name=channel_name or "",
        duration_min=duration_min,
        published_at=published_date,
        annotation=annotation or "",
        tags=list(tags),
        title=title or "",
        published_date_iso=date_iso,
    )


def _digest_file(day: date | None = None, digests_dir: Path | None = None) -> Path:
    digests_dir = digests_dir or _paths.digests_dir()
    d = day or date.today()
    return digests_dir / f"{d.isoformat()}.md"


def merge_and_write_digest(
    new_entries: Iterable[DigestEntry],
    *,
    day: date | None = None,
    digests_dir: Path | None = None,
) -> Path:
    """Мержим новых + существующих записей файла дня по URL. Сортировка по published_at desc.

    Возвращает путь к записанному файлу.
    """
    path = _digest_file(day=day, digests_dir=digests_dir)
    existing = _parse_digest(path)
    merged: dict[str, DigestEntry] = {}
    for e in existing:
        merged[e.url] = e
    for e in new_entries:
        merged[e.url] = e
    sorted_entries = sorted(
        merged.values(),
        key=lambda e: (
            0 if e.published_date_iso else 1,
            e.published_date_iso or "",
        ),
        reverse=True,
    )
    day_date = day or date.today()
    header = f"# Дайджест знаний · {day_date.isoformat()}\n\n"
    body = (
        "\n\n".join(_entry_to_block(e) for e in sorted_entries)
        if sorted_entries
        else "_Нет обработанных видео за день._\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + body + "\n", encoding="utf-8")
    logger.info("Записан дайджест %s (%d записей)", path, len(sorted_entries))
    return path


def rebuild_index(digests_dir: Path | None = None) -> Path:
    digests_dir = digests_dir or _paths.digests_dir()
    digests_dir.mkdir(parents=True, exist_ok=True)
    files = sorted(
        [p for p in digests_dir.glob("*.md") if p.name != "index.md"],
        reverse=True,
    )
    rows: list[str] = []
    for f in files:
        name = f.stem
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", name):
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except Exception:
            continue
        count = 0
        for line in text.splitlines():
            if _URL_IN_BACKTICKS_RE.match(line.strip()):
                count += 1
        rows.append(f"- [{name}]({f.name}) — {count} видео")
    header = "# Индекс дайджестов\n\n"
    body = "\n".join(rows) if rows else "_Пока нет дайджестов._\n"
    index_path = digests_dir / "index.md"
    index_path.write_text(header + body + "\n", encoding="utf-8")
    logger.info("Обновлён index.md (%d дайджестов)", len(rows))
    return index_path


def telegram_message(annotated: AnnotatedVideo) -> str:
    """Render an annotated item in Telegram's HTML subset."""
    from html import escape

    from ..publish.telegram import _markdown_to_telegram_html

    title = escape(annotated.title or annotated.channel_name or "Без названия")
    annotation = _markdown_to_telegram_html(annotated.annotation)
    url = escape(annotated.url, quote=True)
    tags = escape(", ".join(annotated.tags))
    return (
        f'📹 <b>{title}</b>\n{annotation}\n<a href="{url}">Смотреть</a>\nТеги: <code>{tags}</code>'
    )


def publish(annotated: AnnotatedVideo) -> None:
    """Публикуем одно видео: добавляем в digest дня + пишем state."""
    date_iso = _to_date_iso(annotated.published_at)
    day: date | None = None
    if date_iso:
        try:
            day = date.fromisoformat(date_iso)
        except Exception:
            day = None
    entry = annotated_to_digest_entry(
        url=annotated.url,
        channel_name=annotated.channel_name,
        duration_s=annotated.duration_s,
        published_at=annotated.published_at,
        annotation=annotated.annotation,
        tags=annotated.tags,
        title=annotated.title,
    )
    merge_and_write_digest([entry], day=day)
    from ..core.config import get_settings
    from ..publish.telegram import send_to_telegram

    settings = get_settings()
    if (settings.telegram_bot_token or settings.telegram.bot_token) and (
        settings.telegram_channel_id or settings.telegram.channel_id
    ):
        if not send_to_telegram(telegram_message(annotated), annotated.url, settings):
            raise RuntimeError("Telegram publication failed")


__all__ = [
    "DigestEntry",
    "annotated_to_digest_entry",
    "merge_and_write_digest",
    "publish",
    "rebuild_index",
]
