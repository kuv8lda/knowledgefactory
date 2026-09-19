"""Постобработка ответов LLM: вырезание reasoning-блоков, парсинг JSON."""
from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

_REASONING_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"<thinking>(.*?)</thinking>", re.IGNORECASE | re.DOTALL), "thinking"),
    (re.compile(r"\[thinking\](.*?)\[/thinking\]", re.IGNORECASE | re.DOTALL), "[thinking]"),
    (re.compile(r"<reasoning>(.*?)</reasoning>", re.IGNORECASE | re.DOTALL), "reasoning"),
    (re.compile(r"\[reasoning\](.*?)\[/reasoning\]", re.IGNORECASE | re.DOTALL), "[reasoning]"),
]

_JSON_OBJECT_RE = re.compile(r"\{[\s\S]*\}")
_JSON_ARRAY_RE = re.compile(r"\[[\s\S]*\]")


def strip_reasoning(text: str) -> str:
    """Вырезает внутренние рассуждения LLM из ответа.

    Логирует предупреждение, если что-то было вырезано — для отладки.
    """
    if not text:
        return text
    original = text
    removed_any: list[str] = []
    for pattern, name in _REASONING_PATTERNS:
        new_text, n = pattern.subn("", text)
        if n > 0:
            removed_any.append(f"{name} x{n}")
            text = new_text
    text = text.strip()
    if removed_any:
        logger.warning("Вырезаны reasoning-блоки из ответа LLM: %s", ", ".join(removed_any))
        logger.debug("Оригинал (2000 симв): %r", original[:2000])
        logger.debug("После очистки (2000 симв): %r", text[:2000])
    return text


def extract_json(text: str) -> dict[str, Any] | list[Any] | None:
    """Извлекает первый JSON-объект или массив из текста."""
    if not text:
        return None
    stripped = text.strip()

    # Часто LLM оборачивает ```json ... ```
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", stripped, re.IGNORECASE)
    if fence_match:
        candidate = fence_match.group(1).strip()
        try:
            return json.loads(candidate)
        except Exception:
            pass

    # Пробуем распарсить целиком
    try:
        return json.loads(stripped)
    except Exception:
        pass

    # Ищем { ... }
    m = _JSON_OBJECT_RE.search(stripped)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            pass

    # Ищем [ ... ]
    m = _JSON_ARRAY_RE.search(stripped)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            pass
    return None


def extract_json_object(text: str) -> dict[str, Any] | None:
    data = extract_json(text)
    if isinstance(data, dict):
        return data
    return None


def extract_json_array(text: str) -> list[Any] | None:
    data = extract_json(text)
    if isinstance(data, list):
        return data
    return None


def _normalize_tags(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    tags: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        t = item.strip().lower()
        if not t or t in seen:
            continue
        seen.add(t)
        tags.append(t)
    return tags


def parse_annotation_response(raw: str, fallback_transcript_excerpt: str) -> dict[str, Any]:
    """Парсит ответ LLM из промпта annotate_video.txt.

    Формат: {"tags": [...], "new_tags": [...], "annotation": "..."}.
    Если не получилось — используем fallback из первых 200 символов транскрипта.
    """
    cleaned = strip_reasoning(raw)
    parsed = extract_json_object(cleaned)
    fallback_annotation = (fallback_transcript_excerpt or "").strip().replace("\n", " ")[:200]

    if parsed is None:
        logger.error("Не удалось распарсить JSON аннотации; используем fallback 200 симв.")
        logger.debug("Сырой ответ LLM: %r", raw[:1000])
        return {
            "tags": [],
            "new_tags": [],
            "annotation": fallback_annotation,
        }

    tags = _normalize_tags(parsed.get("tags"))
    new_tags = _normalize_tags(parsed.get("new_tags"))
    annotation = str(parsed.get("annotation") or "").strip()
    if not annotation:
        annotation = fallback_annotation
        logger.warning("Аннотация пустая; используем fallback.")

    return {
        "tags": tags,
        "new_tags": new_tags,
        "annotation": annotation,
    }


__all__ = [
    "strip_reasoning",
    "extract_json",
    "extract_json_object",
    "extract_json_array",
    "parse_annotation_response",
]
