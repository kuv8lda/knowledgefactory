"""Stage 2: sentient-фильтр источников LLM (полезно ли за 30 дней).

Ручной запуск через `kf filter`. Не вызывается автоматически из `kf run`.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

from ..core import paths as _paths
from ..core.config import AppSettings, get_settings
from ..core.llm import LlmClient
from ..core.text import extract_json_array

logger = logging.getLogger(__name__)

ACTIONABLE_RU: list[str] = [
    "как ",
    "как:",
    "как.",
    "метод",
    "алгоритм",
    "система",
    "инструкция",
    "пошагово",
    "пошагов",
    "шаги",
    "шаг за шагом",
    "руководство",
    "практика",
    "упражнение",
    "тренировка",
    "техника",
    "прием",
    "с нуля",
    "с нул",
    "за 30",
    "за 21",
    "за 7",
    "за 14",
    "что делать",
    "как начать",
    "как перестать",
    "как стать",
    "начни",
    "начинаем",
    "начните",
    "построй",
    "построить",
    "измени",
    "изменить",
    "прекрати",
    "прекратить",
    "почему ",
    "почему:",
    "почему.",
    "научно",
    "наука",
    "психология",
    "мозг",
    "психика",
    "когнитив",
    "бихевиор",
    "механизм",
    "принцип",
    "модель",
    "теория",
    "концепция",
    "подход",
    "стратегия",
    "стратегич",
    "философия",
    "мышление",
    "размышлен",
    "история ",
    "история:",
    "кейс",
    "опыт",
    "результат",
    "результаты",
    "преображение",
    "трансформация",
    "путь",
    "дорожная карта",
    "саморазвитие",
    "самостоятельно",
    "эффективность",
    "продуктивность",
    "здоровье",
    "здоровый",
    "фитнес",
    "дисциплина",
    "привычка",
    "привычки",
    "мотивация",
    "мотивац",
    "успех",
    "успешн",
    "личностный рост",
    "цель",
    "цели",
    "фокус",
    "внимание",
    "память",
    "обучение",
    "образование",
    "учиться",
    "учеба",
    "знания",
    "книги",
    "книга",
    "чтение",
    "общение",
    "социал",
    "коммуникац",
    "отношения",
    "отношен",
    "любовь",
    "дружба",
    "свидан",
    "знакомств",
    "созависим",
    "границы",
]

ACTIONABLE_EN: list[str] = [
    "how to",
    "how:",
    "method",
    "algorithm",
    "system",
    "framework",
    "step by step",
    "steps to",
    "guide",
    "tutorial",
    "technique",
    "practice",
    "exercise",
    "training",
    "strategy",
    "plan",
    "in 30 days",
    "in 21 days",
    "from scratch",
    "start today",
    "what to do",
    "how to start",
    "how to stop",
    "how to become",
    "build",
    "create",
    "change",
    "stop",
    "start",
    "why we",
    "why you",
    "psychology",
    "science of",
    "brain",
    "cognitive",
    "behavioral",
    "mechanism",
    "bias",
    "model",
    "theory",
    "concept",
    "approach",
    "model of",
    "philosophy",
    "mindset",
    "thinking",
    "case study",
    "experiment",
    "experience",
    "journey",
    "results",
    "transformation",
    "roadmap",
    "how i ",
    "self-improvement",
    "self improvement",
    "personal development",
    "productivity",
    "health",
    "fitness",
    "discipline",
    "habits",
    "motivation",
    "success",
    "goal",
    "focus",
    "memory",
    "learning",
    "education",
    "books",
    "reading",
    "communication",
    "relationship",
    "love",
    "dating",
    "friendship",
    "social skills",
    "boundaries",
    "attachment",
]


def keyword_fallback_channel(name: str, titles: list[str]) -> bool:
    text = (name + " " + " ".join(titles)).lower()
    score = sum(1 for kw in ACTIONABLE_RU + ACTIONABLE_EN if kw in text)
    return score >= 2


def keyword_fallback_video(title: str) -> bool:
    text = title.lower()
    score = sum(1 for kw in ACTIONABLE_RU + ACTIONABLE_EN if kw in text)
    return score >= 2


def progress_file() -> Path:
    return _paths.state_dir() / "stage2_progress.json"


def load_progress() -> dict[str, Any]:
    p = progress_file()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_progress(data: dict[str, Any]) -> None:
    p = progress_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_decision(text: str) -> list[dict[str, Any]]:
    data = extract_json_array(text)
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    return []


def build_channel_prompt(batch: list[str], channel_lookup: dict[str, tuple[str, list[str]]]) -> str:
    lines: list[str] = []
    for i, url in enumerate(batch):
        name, titles = channel_lookup.get(url, ("Unknown", []))
        title_str = "\n".join([f"  - {t}" for t in titles[:5]])
        lines.append(f"{i + 1}. {name}\n{title_str}")
    content = "\n\n".join(lines)
    return f"""You are a strict content curator. Evaluate whether each YouTube channel can help someone improve their life within 30 days. Reject entertainment, clickbait, and low-effort content.

For each channel, output ONLY a JSON array in this exact format:
[{{"url":"<channel_url>","decision":"ACCEPTED|REVIEW_REQUIRED|REJECTED","reason":"<brief>"}}]

Channels:
{content}

IMPORTANT: Output ONLY the JSON array. No explanations, no markdown, no extra text."""


def build_video_prompt(batch: list[str], batch_meta: dict[str, str]) -> str:
    lines: list[str] = []
    for i, url in enumerate(batch):
        title = batch_meta.get(url, "")
        lines.append(f"{i + 1}. {title}\n   {url}")
    content = "\n\n".join(lines)
    return f"""You are a strict content curator. Evaluate whether each video can help someone improve their life within 30 days. Reject entertainment, clickbait, and low-effort content.

For each video, output ONLY a JSON array in this exact format:
[{{"url":"<video_url>","decision":"ACCEPTED|REVIEW_REQUIRED|REJECTED","reason":"<brief>"}}]

Videos:
{content}

IMPORTANT: Output ONLY the JSON array. No explanations, no markdown, no extra text."""


def _collect_channel_titles(
    channels: list[str], settings: AppSettings
) -> dict[str, tuple[str, list[str]]]:
    """Для каждого канала собираем (имя_канала, [первые 5 названий видео]).

    Если playlist не грузится — fallback на пустой список.
    """
    # Ленивый импорт, чтобы не кружить import cycle
    from ..ingest.youtube import fetch_channel_videos, get_video_metadata

    lookup: dict[str, tuple[str, list[str]]] = {}
    for ch in channels:
        names: set[str] = set()
        titles: list[str] = []
        video_urls: list[str] = []
        try:
            video_urls = fetch_channel_videos(ch, 10, settings)
        except Exception as e:
            logger.warning("Не удалось собрать превью канала %s: %s", ch, e)
        for v_url in video_urls[:8]:
            try:
                meta = get_video_metadata(v_url, settings)
            except Exception as e:
                logger.debug("Метаданные %s не даны: %s", v_url, e)
                meta = None
            if meta is None:
                continue
            if meta.channel_name:
                names.add(meta.channel_name)
            if meta.title and len(titles) < 5:
                titles.append(meta.title)
        name = next(iter(names)) if names else ""
        lookup[ch] = (name, titles)
    return lookup


def _collect_video_titles(video_urls: list[str], settings: AppSettings) -> dict[str, str]:
    from ..ingest.youtube import get_video_metadata

    out: dict[str, str] = {}
    for u in video_urls:
        try:
            meta = get_video_metadata(u, settings)
            if meta:
                out[u] = meta.title
        except Exception as e:
            logger.debug("Не даны метаданные видео %s: %s", u, e)
    return out


_OUTPUT_DIR_SUBDIR = "stage2_results"


def _output_dir() -> Path:
    d = _paths.state_dir() / _OUTPUT_DIR_SUBDIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_results(progress: dict[str, Any]) -> None:
    out = _output_dir()
    (out / "accepted_channels.txt").write_text(
        "\n".join(sorted(progress.get("accepted_channels", []))) + "\n",
        encoding="utf-8",
    )
    (out / "rejected_channels.txt").write_text(
        "\n".join(
            sorted(progress.get("rejected_channels", []) + progress.get("review_channels", []))
        )
        + "\n",
        encoding="utf-8",
    )
    (out / "accepted_videos.txt").write_text(
        "\n".join(sorted(progress.get("accepted_videos", []))) + "\n",
        encoding="utf-8",
    )
    (out / "rejected_videos.txt").write_text(
        "\n".join(sorted(progress.get("rejected_videos", []) + progress.get("review_videos", [])))
        + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kf filter", description="Stage2 LLM-фильтр источников")
    parser.add_argument("--channels-only", action="store_true", help="Фильтровать только каналы")
    parser.add_argument(
        "--videos-only", action="store_true", help="Фильтровать только отдельные видео"
    )
    parser.add_argument("--batch-size", type=int, default=50)
    args = parser.parse_args(argv)

    settings = get_settings()
    try:
        llm = LlmClient(settings)
    except Exception as e:
        logger.error("Не удалось инициализировать LLM: %s", e)
        return 2

    src = settings.load_sources_yaml()
    channels = list(src.youtube_channels or [])
    video_urls = settings.load_manual_urls()

    progress = load_progress()
    processed_channels: set[str] = set(progress.get("processed_channels", []))
    processed_videos: set[str] = set(progress.get("processed_videos", []))
    accepted_channels: set[str] = set(progress.get("accepted_channels", []))
    review_channels: set[str] = set(progress.get("review_channels", []))
    rejected_channels: set[str] = set(progress.get("rejected_channels", []))
    accepted_videos: set[str] = set(progress.get("accepted_videos", []))
    review_videos: set[str] = set(progress.get("review_videos", []))
    rejected_videos: set[str] = set(progress.get("rejected_videos", []))

    def _save_all() -> None:
        save_progress(
            {
                "processed_channels": list(processed_channels),
                "accepted_channels": list(accepted_channels),
                "review_channels": list(review_channels),
                "rejected_channels": list(rejected_channels),
                "processed_videos": list(processed_videos),
                "accepted_videos": list(accepted_videos),
                "review_videos": list(review_videos),
                "rejected_videos": list(rejected_videos),
            }
        )
        _write_results(progress)

    if not args.videos_only:
        print(f"Фильтруем каналы: {len(channels)} (batch={args.batch_size})", flush=True)
        channel_lookup = _collect_channel_titles(channels, settings)
        for i in range(0, len(channels), args.batch_size):
            batch = [u for u in channels[i : i + args.batch_size] if u not in processed_channels]
            if not batch:
                continue
            print(
                f"Каналы {i + 1}-{min(i + args.batch_size, len(channels))} из {len(channels)}...",
                flush=True,
            )
            prompt = build_channel_prompt(batch, channel_lookup)
            try:
                response = llm.chat(prompt, temperature=0.3, max_tokens=2000)
                results = parse_decision(response)
            except Exception as e:
                logger.error("LLM ошибка (каналы): %s", e)
                results = []
            if not results:
                results = []
                for u in batch:
                    name, titles = channel_lookup.get(u, ("Unknown", []))
                    decision = "ACCEPTED" if keyword_fallback_channel(name, titles) else "REJECTED"
                    results.append({"url": u, "decision": decision, "reason": "keyword fallback"})
            for item in results:
                u = str(item.get("url", ""))
                if not u:
                    continue
                decision = str(item.get("decision", "REJECTED")).upper()
                if decision == "ACCEPTED":
                    accepted_channels.add(u)
                elif decision == "REVIEW_REQUIRED":
                    review_channels.add(u)
                else:
                    rejected_channels.add(u)
                processed_channels.add(u)
            _save_all()
        print(
            f"Итого каналы: accepted={len(accepted_channels)} "
            f"review={len(review_channels)} rejected={len(rejected_channels)}",
            flush=True,
        )

    if not args.channels_only:
        print(f"Фильтруем видео: {len(video_urls)}", flush=True)
        batch_meta = _collect_video_titles(video_urls, settings)
        for i in range(0, len(video_urls), args.batch_size):
            batch = [u for u in video_urls[i : i + args.batch_size] if u not in processed_videos]
            if not batch:
                continue
            print(
                f"Видео {i + 1}-{min(i + args.batch_size, len(video_urls))} из {len(video_urls)}...",
                flush=True,
            )
            prompt = build_video_prompt(batch, batch_meta)
            try:
                response = llm.chat(prompt, temperature=0.3, max_tokens=2000)
                results = parse_decision(response)
            except Exception as e:
                logger.error("LLM ошибка (видео): %s", e)
                results = []
            if not results:
                results = []
                for u in batch:
                    title = batch_meta.get(u, "")
                    decision = "ACCEPTED" if keyword_fallback_video(title) else "REJECTED"
                    results.append({"url": u, "decision": decision, "reason": "keyword fallback"})
            for item in results:
                u = str(item.get("url", ""))
                if not u:
                    continue
                decision = str(item.get("decision", "REJECTED")).upper()
                if decision == "ACCEPTED":
                    accepted_videos.add(u)
                elif decision == "REVIEW_REQUIRED":
                    review_videos.add(u)
                else:
                    rejected_videos.add(u)
                processed_videos.add(u)
            _save_all()
        print(
            f"Итого видео: accepted={len(accepted_videos)} "
            f"review={len(review_videos)} rejected={len(rejected_videos)}",
            flush=True,
        )

    print(f"\nРезультаты в: {_output_dir()}", flush=True)
    print(f"Прогресс сохранён в: {progress_file()}", flush=True)
    return 0


__all__ = ["main"]
