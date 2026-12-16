"""Сохранение и загрузка JSON/JSONL, транскриптов, состояния."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import yaml

from . import paths as _paths

logger = __import__("logging").getLogger(__name__)


# --- Хеши URL ---


def url_sha256(url: str) -> str:
    normalized = re.sub(r"https?://(www\.)?", "", url).rstrip("/")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


# --- Низкоуровневые JSON/JSONL ---


def load_json(path: Path) -> dict[str, Any] | list[Any]:
    if not path.exists():
        return {}
    try:
        return cast("dict[str, Any] | list[Any]", json.loads(path.read_text(encoding="utf-8")))
    except Exception as e:
        logger.error("Не удалось прочитать JSON %s: %s", path, e)
        return {}


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception as e:
                logger.warning("Невалидная строка %s в %s: %s", lineno, path.name, e)
                continue
            if isinstance(obj, dict):
                rows.append(obj)
    return rows


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_telegram_sent() -> dict[str, dict[str, Any]]:
    return {
        str(row["url_sha256"]): row
        for row in load_jsonl(_paths.state_dir() / "telegram_sent.jsonl")
        if "url_sha256" in row
    }


def is_telegram_sent(url: str) -> bool:
    return url_sha256(url) in load_telegram_sent()


def mark_telegram_sent(url: str, message_id: int | None, chat_id: str) -> None:
    path = _paths.state_dir() / "telegram_sent.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "url_sha256": url_sha256(url),
        "url": url,
        "message_id": message_id,
        "chat_id": str(chat_id),
        "sent_at": _utcnow_iso(),
    }
    data = (json.dumps(record, ensure_ascii=False) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if os.write(fd, data) != len(data):
            raise OSError("Incomplete Telegram state write")
        os.fsync(fd)
    finally:
        os.close(fd)


def clear_telegram_ambiguous(url: str) -> None:
    path = _paths.state_dir() / "telegram_ambiguous.jsonl"
    if not path.exists():
        return
    rows = [row for row in load_jsonl(path) if row.get("url_sha256") != url_sha256(url)]
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".telegram_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


# --- processed_urls ---


def load_processed() -> set[str]:
    rows = load_jsonl(_paths.processed_urls_file())
    out: set[str] = set()
    for r in rows:
        if "sha256" in r:
            out.add(str(r["sha256"]))
        elif "url" in r:
            out.add(url_sha256(str(r["url"])))
    return out


def mark_processed(url: str, sha: str | None = None, meta: dict[str, Any] | None = None) -> None:
    if sha is None:
        sha = url_sha256(url)
    record: dict[str, Any] = {
        "sha256": sha,
        "url": url,
        "ts": _utcnow_iso(),
        "stage": "tagged_and_published",
        "prompt_version": meta.pop("prompt_version", "v1") if meta else "v1",
    }
    if meta:
        record.update({k: v for k, v in meta.items() if k not in record})
    append_jsonl(_paths.processed_urls_file(), record)


# --- no_subtitles ---


def load_no_subtitles() -> list[dict[str, Any]]:
    return load_jsonl(_paths.no_subtitles_file())


def no_subtitles_urls() -> set[str]:
    return {str(r.get("url") or "") for r in load_no_subtitles() if r.get("url")}


def add_no_subtitle(
    url: str,
    channel: str = "",
    title: str = "",
    reason: str = "no_subtitles",
) -> None:
    if url in no_subtitles_urls():
        return
    record = {
        "url": url,
        "channel": channel,
        "title": title,
        "date_added": _utcnow_iso(),
        "reason": reason,
    }
    append_jsonl(_paths.no_subtitles_file(), record)


def remove_no_subtitle(url: str) -> None:
    file = _paths.no_subtitles_file()
    if not file.exists():
        return
    rows = load_no_subtitles()
    kept = [r for r in rows if r.get("url") != url]
    if len(kept) == len(rows):
        return
    with file.open("w", encoding="utf-8") as f:
        for r in kept:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def export_no_subtitles_txt() -> Path:
    rows = load_no_subtitles()
    out = _paths.no_subtitles_txt_export()
    lines: list[str] = []
    for r in rows:
        url = str(r.get("url") or "").strip()
        if not url:
            continue
        lines.append(url)
    out.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    logger.info("Экспортировано %s URL без субтитров в %s", len(lines), out)
    return out


# --- learned_tags ---


def load_learned_tags() -> list[dict[str, Any]]:
    file = _paths.learned_tags_file()
    if not file.exists():
        return []
    try:
        data = yaml.safe_load(file.read_text(encoding="utf-8")) or []
        if isinstance(data, list):
            return [r for r in data if isinstance(r, dict)]
        return []
    except Exception as e:
        logger.error("Не удалось прочитать learned_tags.yaml: %s", e)
        return []


def add_learned_tags(new_tags: list[str], context_url: str = "") -> None:
    if not new_tags:
        return
    file = _paths.learned_tags_file()
    existing = load_learned_tags()
    existing_names = {str(r.get("name") or "").lower() for r in existing}
    ts = _utcnow_iso()
    added = 0
    for t in new_tags:
        name = str(t).strip().lower()
        if not name or name in existing_names:
            continue
        existing.append(
            {
                "name": name,
                "first_seen": ts,
                "seen_count": 1,
                "examples": [context_url] if context_url else [],
            }
        )
        existing_names.add(name)
        added += 1
    if added == 0:
        return
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(yaml.safe_dump(existing, allow_unicode=True, sort_keys=False), encoding="utf-8")
    logger.info("Добавлено %s новых предложенных тегов в learned_tags.yaml", added)


# --- Транскрипты (JSON) ---


def transcript_path(video_id: str) -> Path:
    return _paths.transcripts_dir() / f"{video_id}.json"


def save_transcript(
    video_id: str,
    transcript: str,
    *,
    url: str,
    title: str,
    channel_name: str,
    duration_s: int,
    published_at: str,
    meta: dict[str, Any] | None = None,
) -> Path:
    record: dict[str, Any] = {
        "url": url,
        "video_id": video_id,
        "title": title,
        "channel_name": channel_name,
        "duration_s": int(duration_s),
        "published_at": published_at,
        "transcript": transcript,
    }
    if meta:
        record.update(meta)
    path = transcript_path(video_id)
    save_json(path, record)
    return path


def load_transcript(video_id: str) -> dict[str, Any] | None:
    path = transcript_path(video_id)
    if not path.exists():
        return None
    data = load_json(path)
    if isinstance(data, dict):
        return data
    return None


__all__ = [
    "add_learned_tags",
    "add_no_subtitle",
    "append_jsonl",
    "export_no_subtitles_txt",
    "load_json",
    "load_jsonl",
    "load_learned_tags",
    "load_no_subtitles",
    "load_processed",
    "load_transcript",
    "mark_processed",
    "no_subtitles_urls",
    "remove_no_subtitle",
    "save_json",
    "save_transcript",
    "transcript_path",
    "url_sha256",
]
