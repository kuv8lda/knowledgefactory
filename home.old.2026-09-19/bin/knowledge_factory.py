#!/usr/bin/env python3
"""Knowledge Factory 2.0 — thin I/O layer for YouTube ingestion and storage."""
from __future__ import annotations

import os
import re
import json
import time
import random
from typing import Tuple, Dict, Any, List
from pathlib import Path
from datetime import datetime, timezone
import subprocess as _subprocess
import shlex as _shlex

from config import (
    OKF_DIR, SOURCES_DIR, LOGS_DIR, CHANNELS_FILE, RSS_FILE, STATE_FILE, ERROR_LOG,
    PROXY_HTTP, PROXY_SOCKS, CHUNK_TOKENS, MAX_TRANSCRIPT_CHARS, PRIORITY_TOPIC, MODEL,
    url_sha256, is_processed, mark_processed, save_note, notify_telegram,
    call_llm, chunked_summarize, classify_and_tag, log_error, ensure_dirs, PROMPTS,
)

logger = __import__("logging").getLogger("knowledge_factory")
__import__("logging").basicConfig(level=__import__("logging").INFO, format="%(asctime)s %(levelname)s %(message)s")


# --- Transcript fetching ---


def _yt_dlp_base_args() -> List[str]:
    return [
        "/home/kirill/.local/bin/yt-dlp",
        "--no-warnings",
        "--ffmpeg-location", "/usr/bin/ffmpeg",
    ]


def _run_yt_dlp(args: List[str]) -> Tuple[int, str, str]:
    # If extraction hits browser cookie issues, fall back to a direct cookie file
    base = _yt_dlp_base_args()
    for attempts in (base + args, base + ["--cookies", "/tmp/yt_cookies.txt"] + args):
        env = _proxy_env()
        try:
            p = _subprocess.run(attempts, capture_output=True, text=True, env=env, timeout=120)
            if p.returncode == 0:
                return p.returncode, p.stdout, p.stderr
        except Exception as e:
            return 1, "", str(e)
    return 1, "", "yt-dlp failed"


# --- Playwright browser extraction ---


_BROWSER = None


def _get_browser():
    """Launch persistent Chromium through xray proxy using a copied Vivaldi profile."""
    global _BROWSER
    if _BROWSER is not None:
        return _BROWSER

    from playwright.sync_api import sync_playwright
    import tempfile, shutil

    src = Path.home() / ".config" / "vivaldi"
    if not src.exists():
        src = Path.home() / ".config" / "google-chrome"

    dst = Path(tempfile.gettempdir()) / "playwright-vivaldi-profile"
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("Singleton*", "lock", "*.lock", "Crashpad", "GPUCache"))

    pw = sync_playwright().start()
    _BROWSER = pw.chromium.launch_persistent_context(
        user_data_dir=str(dst),
        headless=False,
        proxy={"server": PROXY_HTTP} if PROXY_HTTP else None,
        args=["--disable-blink-features=AutomationControlled"],
        viewport={"width": 1280, "height": 800},
        locale="en-US",
    )
    return _BROWSER


def fetch_channel_videos_playwright(channel_id: str, max_videos: int = 5) -> List[str]:
    """Fetch recent video URLs from a YouTube channel via Playwright."""
    if not channel_id.startswith("http"):
        channel_id = f"https://www.youtube.com/{channel_id}" if channel_id.startswith("@") else f"https://www.youtube.com/c/{channel_id}"

    ctx = _get_browser()
    page = ctx.new_page()
    urls = []

    try:
        page.goto(channel_id, timeout=60000, wait_until="domcontentloaded")
        page.wait_for_selector("ytd-rich-item-renderer, ytd-grid-video-renderer, ytd-video-renderer", timeout=30000)

        anchors = page.eval_on_selector_all(
            "ytd-rich-item-renderer ytd-rich-grid-media a#thumbnail,"
            "ytd-grid-video-renderer ytd-thumbnail a,"
            "ytd-video-renderer ytd-thumbnail a",
            """els => els.map(e => e.href).filter(h => h && '/watch?v=' in h)""",
        )

        seen = set()
        for u in anchors:
            if u not in seen:
                seen.add(u)
                urls.append(u)
            if len(urls) >= max_videos:
                break
    except Exception as e:
        log_error(f"Playwright channel fetch failed for {channel_id}: {e}")
    finally:
        page.close()

    return urls[:max_videos]


def fetch_transcript_playwright(video_id: str, url: str) -> Tuple[str, str]:
    """Fetch transcript via Playwright by opening the transcript panel."""
    ctx = _get_browser()
    page = ctx.new_page()
    transcript_text = ""
    used_method = "none"

    try:
        page.goto(url, timeout=60000, wait_until="domcontentloaded")

        # Open transcript button
        page.click("button[aria-label='Show transcript']", timeout=20000)
        page.wait_for_selector("ytd-transcript-renderer", timeout=20000)

        # Wait for segments to load
        page.wait_for_timeout(2000)

        segments = page.eval_on_selector_all(
            "ytd-transcript-renderer ytd-transcript-body-renderer div.cue",
            """els => els.map(e => e.innerText).join('\\n')""",
        )
        transcript_text = segments.strip()
        used_method = "playwright_dom"
    except Exception as e:
        log_error(f"Playwright transcript failed for {video_id}: {e}")
    finally:
        page.close()

    return transcript_text[:MAX_TRANSCRIPT_CHARS] if transcript_text else "", used_method


def _close_browser():
    global _BROWSER
    if _BROWSER is not None:
        try:
            _BROWSER.close()
        except Exception:
            pass
        _BROWSER = None


def _extract_video_id(url: str) -> str:
    m = re.search(r"(?:v=|/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else url


def fetch_subtitles(video_id: str, url: str) -> Tuple[str, str]:
    """Primary path: fetch YouTube subtitles via youtube-transcript-api and return clean text."""
    transcript_text = ""
    used_method = "none"
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        from youtube_transcript_api.formatters import TextFormatter
        api = YouTubeTranscriptApi()
        segments = api.fetch(video_id, languages=["en", "ru"])
        formatter = TextFormatter()
        raw_text = formatter.format_transcript(segments)
        # Prefer English output; if mostly non-English, mark for translation/fallback
        en_ratio = _english_char_ratio(raw_text)
        if en_ratio >= 0.5:
            transcript_text = raw_text
            used_method = "youtube_transcript_api_en"
        else:
            # fallback to source language; translation handled later by LLM if needed
            transcript_text = raw_text
            used_method = "youtube_transcript_api_source"
    except Exception as e:
        log_error(f"YouTubeTranscriptApi failed for {video_id}: {e}")

    if transcript_text:
        logger.info("Subtitles fetched via %s (%d chars)", used_method, len(transcript_text))

    return transcript_text[:MAX_TRANSCRIPT_CHARS] if transcript_text else "", used_method


def _english_char_ratio(text: str) -> float:
    if not text:
        return 1.0
    latin = sum(1 for c in text if ('a' <= c.lower() <= 'z') or c in " ,.;:!?'-\n")
    return latin / max(len(text), 1)


def fetch_transcript(video_id: str, url: str) -> Tuple[str, str]:
    """Fallback transcript fetch: youtube-transcript-api or audio+Whisper."""
    transcript_text = ""
    used_method = "none"

    # 1) youtube-transcript-api
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        from youtube_transcript_api.formatters import TextFormatter
        api = YouTubeTranscriptApi()
        segments = api.fetch(video_id, languages=["en"])
        formatter = TextFormatter()
        transcript_text = formatter.format_transcript(segments)
        used_method = "youtube_transcript_api"
    except Exception as e:
        log_error(f"YouTubeTranscriptApi failed for {video_id}: {e}")

    # 2) yt-dlp audio + faster-whisper fallback
    if not transcript_text:
        try:
            rc, out, err = _run_yt_dlp([
                "-x", "--audio-format", "wav",
                "-o", f"/tmp/{video_id}.%(ext)s",
                url,
            ])
            audio_path = f"/tmp/{video_id}.wav"
            audio_ok = rc == 0 and os.path.exists(audio_path)
            if not audio_ok:
                possible = [p for p in [f"/tmp/{video_id}.m4a", f"/tmp/{video_id}.mp3", f"/tmp/{video_id}.webm", f"/tmp/{video_id}.wav"] if os.path.exists(p)]
                if possible:
                    audio_path = possible[0]
                    audio_ok = True
            if audio_ok:
                try:
                    wav16_path = f"/tmp/{video_id}_16k.wav"
                    if not os.path.exists(wav16_path):
                        ffmpeg_cmd = ["/usr/bin/ffmpeg", "-y", "-i", audio_path, "-ac", "1", "-ar", "16000", "-af", "aresample=resampler=soxr", wav16_path]
                        ff = _subprocess.run(ffmpeg_cmd, capture_output=True, text=True, timeout=120, env=_proxy_env())
                        if ff.returncode != 0:
                            log_error(f"ffmpeg downsample failed for {video_id}: {ff.stderr[:120]}")
                            wav16_path = audio_path
                    else:
                        wav16_path = audio_path

                    from faster_whisper import WhisperModel
                    model = WhisperModel("small", device="cpu", compute_type="int8")
                    segments, _ = model.transcribe(wav16_path, beam_size=5, language="en")
                    transcript_text = " ".join(seg.text for seg in segments).strip()
                    used_method = "faster_whisper"
                except Exception as e:
                    log_error(f"Whisper transcription failed for {video_id}: {e}")
            else:
                log_error(f"yt-dlp audio failed for {video_id}: {err[:200]}")
        except Exception as e:
            log_error(f"Audio extraction failed for {video_id}: {e}")

    if transcript_text:
        logger.info("Transcript fetched via %s (%d chars)", used_method, len(transcript_text))

    return transcript_text[:MAX_TRANSCRIPT_CHARS] if transcript_text else "", used_method


def translate_text_to_en(text: str) -> str:
    """Translate non-English text to English using LLM."""
    if not text:
        return ""
    try:
        prompt = PROMPTS["translate_to_en"].format(text=text[:12000])
        translated = call_llm(prompt, temperature=0.1, max_tokens=2000)
        translated = translated.strip()
        # Strip LLM meta-commentary / chain-of-thought leakage
        bad_prefixes = (
            "got it", "let me", "first line", "next:", "→", "translation:", "english translation:",
            "here is", "the translation is", "translated text:", "output:", "result:",
        )
        lines = translated.splitlines()
        cleaned = []
        for line in lines:
            low = line.strip().lower()
            if low.startswith(bad_prefixes):
                continue
            cleaned.append(line)
        cleaned_text = "\n".join(cleaned).strip()
        # If cleanup removed everything, return raw as last resort
        return cleaned_text or translated
    except Exception as e:
        log_error(f"Translation failed: {e}")
        return text


def _proxy_env() -> dict:
    env = os.environ.copy()
    env.setdefault("HTTPS_PROXY", PROXY_HTTP)
    env.setdefault("HTTP_PROXY", PROXY_HTTP)
    return env


def _get_title(video_id: str, url: str) -> str:
    """Get video title via yt-dlp metadata."""
    rc, out, err = _run_yt_dlp(["--dump-json", "--skip-download", url])
    if rc == 0:
        try:
            meta = json.loads(out.splitlines()[0])
            return meta.get("title", f"Video {video_id}")
        except Exception:
            pass
    log_error(f"Title fetch failed for {video_id}: {err[:200]}")
    return f"Video {video_id}"


def process_video(url: str, priority_boost: bool = False) -> bool:
    """Full pipeline for a single video URL."""
    m = re.search(r"(?:v=|/)([A-Za-z0-9_-]{11})", url)
    video_id = m.group(1) if m else url
    sha = url_sha256(url)

    if is_processed(sha):
        logger.info("Already processed: %s", url)
        return False

    # Primary: yt-dlp audio download + faster-whisper transcription
    text = ""
    used_method = "none"
    audio_path = f"/tmp/{video_id}.wav"
    try:
        rc, out, err = _run_yt_dlp([
            "-x", "--audio-format", "wav",
            "-o", f"/tmp/{video_id}.%(ext)s",
            url,
        ])
        audio_ok = rc == 0 and os.path.exists(audio_path)
        if not audio_ok:
            possible = [p for p in [
                f"/tmp/{video_id}.m4a",
                f"/tmp/{video_id}.mp3",
                f"/tmp/{video_id}.webm",
                f"/tmp/{video_id}.wav",
            ] if os.path.exists(p)]
            if possible:
                audio_path = possible[0]
                audio_ok = True
        if audio_ok:
            try:
                wav16_path = f"/tmp/{video_id}_16k.wav"
                if not os.path.exists(wav16_path):
                    ffmpeg_cmd = [
                        "/usr/bin/ffmpeg",
                        "-y", "-i", audio_path,
                        "-ac", "1", "-ar", "16000",
                        "-af", "aresample=resampler=soxr",
                        wav16_path,
                    ]
                    ff = _subprocess.run(ffmpeg_cmd, capture_output=True, text=True, timeout=120, env=_proxy_env())
                    if ff.returncode != 0:
                        log_error(f"ffmpeg downsample failed for {video_id}: {ff.stderr[:120]}")
                        wav16_path = audio_path
                else:
                    wav16_path = audio_path

                from faster_whisper import WhisperModel
                model = WhisperModel("small", device="cpu", compute_type="int8")
                segments, _ = model.transcribe(wav16_path, beam_size=5, language="en")
                text = " ".join(seg.text for seg in segments).strip()
                used_method = "faster_whisper"
            except Exception as e:
                log_error(f"Whisper transcription failed for {video_id}: {e}")
        else:
            log_error(f"yt-dlp audio failed for {video_id}: {err[:200]}")
    except Exception as e:
        log_error(f"Audio extraction failed for {video_id}: {e}")

    # Fallback: Playwright DOM transcript
    if not text:
        text, used_method = fetch_transcript_playwright(video_id, url)

    if not text:
        log_error(f"No text extracted for {url}")
        return False

    summary = chunked_summarize(text)
    if not summary:
        log_error(f"Empty summary for {url}")
        return False

    title = _get_title(video_id, url)
    topic, tags, priority = classify_and_tag(text + "\n\n" + summary)
    if PRIORITY_TOPIC and PRIORITY_TOPIC.lower() in (title + " " + text + " " + summary).lower():
        priority = max(priority, 0.9)

    path = save_note(topic, title, url, summary, tags, priority, sha)
    mark_processed(sha, url, topic)
    logger.info("Saved: %s", path)
    return True


def fetch_channel_videos(channel_id: str, max_videos: int = 5) -> List[str]:
    """Fetch recent video URLs from a YouTube channel using yt-dlp with direct cookies."""
    if not channel_id.startswith("http"):
        channel_id = f"https://www.youtube.com/{channel_id}" if channel_id.startswith("@") else f"https://www.youtube.com/c/{channel_id}"

    rc, out, err = _run_yt_dlp([
        "--flat-playlist", "--print", "%(url)s",
        "--playlist-end", str(max_videos),
        channel_id,
    ])
    urls = [line.strip() for line in out.splitlines() if line.strip().startswith("http")]
    if urls:
        return urls[:max_videos]

    log_error(f"Channel fetch failed for {channel_id}: {err[:200]}")
    return []


def fetch_rss_items(rss_url: str, max_items: int = 5) -> List[Dict[str, str]]:
    """Fetch RSS feed items."""
    try:
        import feedparser
        proxies = {"http": PROXY_HTTP, "https": PROXY_HTTP} if PROXY_HTTP else {}
        feed = feedparser.parse(rss_url, request_headers={"User-Agent": "KnowledgeFactory/2.0"})
        items = []
        for entry in feed.entries[:max_items]:
            items.append({
                "url": entry.get("link", ""),
                "title": entry.get("title", "Untitled"),
                "text": entry.get("summary", "") or entry.get("description", ""),
            })
        return items
    except Exception as e:
        log_error(f"RSS fetch failed for {rss_url}: {e}")
        return []


def process_rss_item(item: Dict[str, str]) -> bool:
    """Process a single RSS item."""
    url = item.get("url", "")
    text = item.get("text", "")
    title = item.get("title", "RSS item")

    if not url:
        return False

    sha = url_sha256(url)
    if is_processed(sha):
        return False

    if not text:
        text = title

    summary = chunked_summarize(text)
    if not summary:
        return False

    topic, tags, priority = classify_and_tag(text + "\n\n" + summary)
    path = save_note(topic, title, url, summary, tags, priority, sha)
    mark_processed(sha, url, topic)
    logger.info("Saved RSS: %s", path)
    return True


def process_video_url(url: str) -> bool:
    """Public wrapper used by autonomous_cycle."""
    try:
        import config as _cfg
        m = re.search(r"(?:v=|/)([A-Za-z0-9_-]{11})", url)
        video_id = m.group(1) if m else url
        sha = _cfg.url_sha256(url)
        if _cfg.is_processed(sha):
            logger.info("Already processed: %s", url)
            return False
        from knowledge_factory import process_video
        return process_video(url)
    except Exception as e:
        log_error(f"process_video_url failed for {url}: {e}")
        return False


def ingest_text(url: str, text: str, title: str = "") -> bool:
    """Manually ingest raw text as a knowledge item."""
    ensure_dirs()
    sha = url_sha256(url)
    if is_processed(sha):
        logger.info("Already ingested: %s", url)
        return False

    summary = chunked_summarize(text)
    if not summary:
        logger.error("Empty summary for manual ingest %s", url)
        return False

    if not title:
        title = f"Manual ingest {sha[:8]}"

    topic, tags, priority = classify_and_tag(text + "\n\n" + summary)
    path = save_note(topic, title, url, summary, tags, priority, sha)
    mark_processed(sha, url, topic)
    logger.info("Saved manual ingest: %s", path)
    notify_telegram(f"Knowledge Factory: manual ingest saved to {path.name}")
    return True
