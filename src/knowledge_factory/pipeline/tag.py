"""Тегирование + аннотация одного видео. Один LLM-вызов на одно видео."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from ..core import paths as _paths
from ..core import storage as _storage
from ..core.config import AppSettings, Topic, get_settings
from ..core.llm import LlmClient
from ..core.text import parse_annotation_response
from ..ingest.youtube import VideoWithTranscript

logger = logging.getLogger(__name__)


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
    new_tags: list[str]


def _topics_block(topics: list[Topic]) -> str:
    lines: list[str] = []
    for t in topics:
        lines.append(f"- {t.name}: {t.description}")
    return "\n".join(lines) or "(список пуст)"


def load_prompt_template() -> str:
    file = _paths.prompts_dir() / "annotate_video.txt"
    if not file.exists():
        raise FileNotFoundError(f"Промпт не найден: {file}")
    return file.read_text(encoding="utf-8")


def annotate_one(
    video: VideoWithTranscript,
    *,
    llm: LlmClient,
    topics: list[Topic],
    prompt_template: str | None = None,
) -> AnnotatedVideo:
    template = prompt_template or load_prompt_template()
    transcript_excerpt = (video.transcript or "").strip()[:15000]
    topics_txt = _topics_block(topics)
    prompt = template.format(transcript=transcript_excerpt, topics=topics_txt)
    raw = llm.chat(prompt, temperature=0.3, max_tokens=1200)
    parsed = parse_annotation_response(raw, fallback_transcript_excerpt=video.transcript or "")
    tags = list(parsed["tags"])
    new_tags = list(parsed["new_tags"])
    annotation = str(parsed["annotation"]).strip()
    if new_tags:
        try:
            _storage.add_learned_tags(new_tags, context_url=video.url)
        except Exception as e:
            logger.warning("Не удалось записать learned_tags: %s", e)
    return AnnotatedVideo(
        url=video.url,
        video_id=video.video_id,
        title=video.title,
        channel_name=video.channel_name,
        duration_s=video.duration_s,
        published_at=video.published_at,
        annotation=annotation,
        tags=tags,
        new_tags=new_tags,
    )


def annotate_many(
    videos: list[VideoWithTranscript],
    settings: AppSettings | None = None,
    llm: LlmClient | None = None,
) -> list[AnnotatedVideo]:
    settings = settings or get_settings()
    llm = llm or LlmClient(settings)
    topics = settings.load_topics()
    template = load_prompt_template()
    results: list[AnnotatedVideo] = []
    for i, v in enumerate(videos, 1):
        logger.info("[%d/%d] Аннотация %s", i, len(videos), v.video_id)
        try:
            results.append(annotate_one(v, llm=llm, topics=topics, prompt_template=template))
        except Exception as e:
            logger.error("Ошибка аннотации %s: %s; используем fallback 200 симв", v.url, e)
            fallback_ann = (v.transcript or "").replace("\n", " ")[:200].strip()
            results.append(
                AnnotatedVideo(
                    url=v.url,
                    video_id=v.video_id,
                    title=v.title,
                    channel_name=v.channel_name,
                    duration_s=v.duration_s,
                    published_at=v.published_at,
                    annotation=fallback_ann,
                    tags=[],
                    new_tags=[],
                )
            )
    return results


__all__ = ["AnnotatedVideo", "annotate_one", "annotate_many"]
