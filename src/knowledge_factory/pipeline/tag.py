"""Аннотация видео: LLM -> теги + 2-3 предложения.

Вариант А (Навигатор):
- Простая схема: tags[], new_tags[], annotation (2-3 предложения).
- clean_transcript + smart_truncate до LLM.
- response_format={"type": "json_object"}.
- prompt_version="v1" пишет mark_processed (core/storage.py).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.config import Topic
from ..core.llm import LlmClient
from ..core.paths import prompts_dir
from ..core.text import clean_transcript, parse_annotation_response, smart_truncate
from ..ingest.youtube import VideoWithTranscript

logger = logging.getLogger(__name__)


class AnnotationError(RuntimeError):
    """LLM вернул невалидный ответ."""


@dataclass(slots=True)
class AnnotatedVideo:
    url: str
    video_id: str
    title: str
    channel_name: str
    duration_s: int | None
    published_at: Any
    annotation: str
    tags: list[str]
    new_tags: list[str] = field(default_factory=list)


def load_prompt_template(path: Path | None = None) -> str:
    """Загрузка промпта annotate_video.txt из prompts_dir/."""
    p = path or prompts_dir() / "annotate_video.txt"
    if not p.exists():
        raise FileNotFoundError(f"Prompt template not found: {p}")
    return p.read_text(encoding="utf-8")


def _topics_block(topics: list[Topic]) -> str:
    lines: list[str] = []
    for t in topics:
        if isinstance(t, dict):
            tag = t.get("tag") or t.get("name") or ""
            desc = t.get("description") or ""
        else:
            tag = getattr(t, "tag", None) or getattr(t, "name", "") or ""
            desc = getattr(t, "description", "") or ""
        if desc:
            lines.append(f"- {tag}: {desc}")
        elif tag:
            lines.append(f"- {tag}")
    return "\n".join(lines)


def _normalize_tags(tags: list[str]) -> list[str]:
    """Оставляем только имя тега: LLM иногда копирует строку 'name: description'."""
    out: list[str] = []
    for t in tags:
        name = str(t).split(":", 1)[0].strip()
        if name and name not in out:
            out.append(name)
    return out


def annotate_one(
    video: VideoWithTranscript,
    *,
    llm: LlmClient,
    topics: list[Topic],
    prompt_template: str | None = None,
) -> AnnotatedVideo:
    """Аннотация одного видео. Выбрасывает AnnotationError при ошибке парсинга."""
    template = prompt_template or load_prompt_template()
    cleaned = clean_transcript(video.transcript or "")
    cfg = llm.settings.annotation
    transcript_excerpt = smart_truncate(
        cleaned,
        min_chars=cfg.min_chars,
        max_chars=cfg.max_chars,
        head_pct=cfg.head_pct,
        tail_pct=cfg.tail_pct,
    )
    topics_txt = _topics_block(topics)
    prompt = (
        template.replace("{title}", (video.title or "").strip() or "(unknown)")
        .replace("{channel}", (video.channel_name or "").strip() or "(unknown)")
        .replace("{transcript}", transcript_excerpt)
        .replace("{topics}", topics_txt)
    )

    try:
        raw = llm.chat(
            prompt,
            response_format={"type": "json_object"},
            temperature=0.2,
            max_tokens=4096,
        )
    except Exception as e:
        logger.warning("LLM ошибка на %s: %s", video.video_id, e)
        raise AnnotationError(f"LLM call failed: {e}") from e

    parsed = parse_annotation_response(raw)
    if parsed is None:
        logger.error("Не удалось распарсить ответ на %s", video.video_id)
        raise AnnotationError("Failed to parse LLM response")

    return AnnotatedVideo(
        url=video.url,
        video_id=video.video_id,
        title=video.title,
        channel_name=video.channel_name,
        duration_s=video.duration_s,
        published_at=video.published_at,
        annotation=parsed["annotation"],
        tags=_normalize_tags(parsed["tags"]),
        new_tags=parsed["new_tags"],
    )


def annotate_many(
    videos: list[VideoWithTranscript],
    *,
    llm: LlmClient,
    topics: list[Topic],
) -> list[AnnotatedVideo]:
    """Аннотация пачки. Пропускает плохие ответы (AnnotationError, Exception)."""
    results: list[AnnotatedVideo] = []
    total = len(videos)
    for i, v in enumerate(videos, start=1):
        try:
            logger.info("[%d/%d] Аннотация %s", i, total, v.video_id)
            results.append(annotate_one(v, llm=llm, topics=topics))
        except AnnotationError as e:
            logger.warning(
                "Ошибка аннотации на %s (AnnotationError): %s; пропускаем",
                v.video_id,
                e,
            )
            continue
        except Exception as e:
            logger.warning(
                "Неожиданная ошибка аннотации на %s: %r; пропускаем",
                v.video_id,
                e,
            )
            continue
    return results


__all__ = [
    "AnnotatedVideo",
    "AnnotationError",
    "annotate_many",
    "annotate_one",
    "load_prompt_template",
]
