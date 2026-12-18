"""Постобработка ответов LLM: вырезание reasoning-блоков, парсинг JSON."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, cast

logger = logging.getLogger(__name__)

_REASONING_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"<thinking>(.*?)</thinking>", re.IGNORECASE | re.DOTALL), "thinking"),
    (re.compile(r"\[thinking\](.*?)\[/thinking\]", re.IGNORECASE | re.DOTALL), "[thinking]"),
    (re.compile(r"<reasoning>(.*?)</reasoning>", re.IGNORECASE | re.DOTALL), "reasoning"),
    (re.compile(r"\[reasoning\](.*?)\[/reasoning\]", re.IGNORECASE | re.DOTALL), "[reasoning]"),
]

_JSON_OBJECT_RE = re.compile(r"\{[\s\S]*\}")
_JSON_ARRAY_RE = re.compile(r"\[[\s\S]*\]")

_AD_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"спонсор\s+(этого\s+)?видео", re.IGNORECASE),
    re.compile(r"спонсируем(ый|ая|ое|ые|ого|ой)", re.IGNORECASE),
    re.compile(r"sponsored\s+by", re.IGNORECASE),
    re.compile(r"this\s+video\s+is\s+sponsored", re.IGNORECASE),
    re.compile(r"промокод", re.IGNORECASE),
    re.compile(r"промо[\s-]?код", re.IGNORECASE),
    re.compile(r"promo\s*code", re.IGNORECASE),
    re.compile(r"ссылка\s+в\s+описании", re.IGNORECASE),
    re.compile(r"link\s+in\s+description", re.IGNORECASE),
    re.compile(r"при\s+поддержке", re.IGNORECASE),
]


def _is_ad_sentence(sent: str) -> bool:
    return any(p.search(sent) for p in _AD_PATTERNS)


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
            return cast("dict[str, Any] | list[Any] | None", json.loads(candidate))
        except Exception:
            pass

    # Пробуем распарсить целиком
    try:
        return cast("dict[str, Any] | list[Any] | None", json.loads(stripped))
    except Exception:
        pass

    # Ищем { ... }
    m = _JSON_OBJECT_RE.search(stripped)
    if m:
        try:
            return cast("dict[str, Any] | list[Any] | None", json.loads(m.group(0)))
        except Exception:
            pass

    # Ищем [ ... ]
    m = _JSON_ARRAY_RE.search(stripped)
    if m:
        try:
            return cast("dict[str, Any] | list[Any] | None", json.loads(m.group(0)))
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


def clean_transcript(text: str) -> str:
    """Безопасная очистка транскрипта без LLM.

    - Убирает соседние дубликаты строк (YouTube auto-subs).
    - Удаляет предложения с явными маркерами рекламы.
    - НЕ убирает стоп-слова (LLM их игнорирует).
    - НЕ удаляет окна вокруг маркеров.
    """
    if not text:
        return text

    lines = text.split("\n")
    cleaned: list[str] = []
    prev: str | None = None
    for line in lines:
        s = line.strip()
        if s == prev:
            continue
        cleaned.append(s)
        prev = s
    text = "\n".join(cleaned)

    sentences = re.split(r"(?<=[.!?])\s+", text)
    kept: list[str] = []
    for sent in sentences:
        if _is_ad_sentence(sent):
            continue
        kept.append(sent)
    text = " ".join(kept)

    text = re.sub(r"\s+", " ", text).strip()
    return text


def smart_truncate(
    text: str,
    *,
    min_chars: int = 4000,
    max_chars: int = 15000,
    head_pct: float = 0.5,
    tail_pct: float = 0.25,
) -> str:
    """Умное усечение: head + tail, с ограничениями.

    - Короткое видео (<= max_chars) — не трогаем.
    - Среднее — 50% head + 25% tail от max_chars.
    - Длинное — до max_chars.
    - min_chars — минимальная длина для коротких видео.
    """
    spans = smart_truncate_spans(
        len(text), min_chars=min_chars, max_chars=max_chars, head_pct=head_pct, tail_pct=tail_pct
    )
    return "\n\n[... middle omitted ...]\n\n".join(text[start:end] for start, end in spans)


def smart_truncate_spans(
    length: int, *, min_chars: int, max_chars: int, head_pct: float, tail_pct: float
) -> tuple[tuple[int, int], ...]:
    """Return original character ranges used by the head/tail preview."""
    if length <= max_chars:
        return ((0, length),)
    effective_min = min(min_chars, max_chars)

    total_pct = head_pct + tail_pct
    if total_pct <= 0:
        return ((0, max_chars),)
    head = int(max_chars * head_pct / total_pct)
    tail = max_chars - head

    if head < effective_min // 2:
        head = effective_min // 2
        tail = max_chars - head
    if tail < effective_min // 4:
        tail = effective_min // 4
        head = max_chars - tail

    if head + tail > max_chars:
        total = head + tail
        head = int(head * max_chars / total)
        tail = max_chars - head

    return (0, head), (length - tail, length)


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


def parse_annotation_response(raw: str) -> dict[str, Any] | None:
    """Парсит ответ LLM. Возвращает None при ошибке.

    Ожидаемая схема:
    {"tags": [...], "new_tags": [...], "annotation": "..."}
    Обязательные поля: tags (непустой список), annotation (2-3 предложения).
    """
    cleaned = strip_reasoning(raw)
    logger.debug("Сырой ответ LLM (2000 симв): %r", cleaned[:2000])
    parsed = extract_json_object(cleaned)
    logger.debug("extract_json_object вернул: %r (тип: %s)", parsed, type(parsed).__name__)
    if parsed is None:
        logger.error("Не удалось распарсить JSON аннотации")
        return None
    if not isinstance(parsed, dict):
        logger.error("parsed не dict: %r", type(parsed).__name__)
        return None

    tags = _normalize_tags(parsed.get("tags"))
    new_tags = _normalize_tags(parsed.get("new_tags"))
    annotation = str(parsed.get("annotation") or "").strip()

    if not tags:
        logger.error("tags пустой")
        return None
    if not annotation:
        logger.error("Аннотация пустая")
        return None

    return {
        "tags": tags,
        "new_tags": new_tags,
        "annotation": annotation,
    }


__all__ = [
    "clean_transcript",
    "extract_json",
    "extract_json_array",
    "extract_json_object",
    "parse_annotation_response",
    "smart_truncate",
    "strip_reasoning",
]
