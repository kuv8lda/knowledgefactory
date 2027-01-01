"""Сбор метаданных и транскриптов с YouTube."""

from __future__ import annotations

import html
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..core import paths as _paths
from ..core import storage as _storage
from ..core.config import AppSettings, SourcesYaml, get_settings

logger = logging.getLogger(__name__)

_VIDEO_ID_RE = re.compile(r"(?:v=|/)([A-Za-z0-9_-]{11})")


@dataclass(slots=True)
class VideoCandidate:
    url: str
    video_id: str
    source_type: str  # "channel" | "manual"
    source_channel: str = ""


@dataclass(slots=True)
class VideoMetadata:
    url: str
    video_id: str
    title: str
    channel_name: str = ""
    duration_s: int | None = None
    published_at: datetime | None = None
    thumbnail: str = ""


@dataclass(slots=True)
class VideoWithTranscript:
    url: str
    video_id: str
    transcript: str
    title: str
    channel_name: str = ""
    duration_s: int | None = None
    published_at: datetime | None = None


def extract_video_id(url: str) -> str:
    m = _VIDEO_ID_RE.search(url)
    return m.group(1) if m else url.strip()


def _proxy_env(settings: AppSettings) -> dict[str, str]:
    # The downloader does not need worker secrets or Python import overrides.
    permitted = {
        "PATH",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
    env = {name: value for name, value in os.environ.items() if name in permitted}
    if settings.https_proxy:
        env.setdefault("HTTPS_PROXY", settings.https_proxy)
    if settings.http_proxy:
        env.setdefault("HTTP_PROXY", settings.http_proxy)
    return env


def _yt_dlp_base_args(settings: AppSettings) -> list[str]:
    args = [
        sys.executable,
        "-I",
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--no-plugin-dirs",
        "--no-cache-dir",
        "--no-warnings",
        "--js-runtimes",
        "deno",
    ]
    # Пауза между запросами к YouTube — без неё VPS-адрес быстро ловит
    # "rate-limited for up to an hour" уже на паре сотен последовательных запросов
    # (сканирование каналов + метаданные видео), даже без параллелизма.
    sleep_s = getattr(settings.processing, "yt_dlp_sleep_requests_s", 2.0)
    args.extend(["--sleep-requests", str(sleep_s)])
    cookies = settings.cookies.file
    cookies_path = Path(cookies)
    if not cookies_path.is_absolute():
        cookies_path = _paths.project_root() / cookies_path
    if cookies_path.exists():
        args.extend(["--cookies", str(cookies_path)])
    return args


def _run_yt_dlp(args: list[str], settings: AppSettings, timeout: int = 120) -> tuple[int, str, str]:
    cmd = _yt_dlp_base_args(settings) + args
    env = _proxy_env(settings)
    try:
        with tempfile.TemporaryDirectory(prefix="kf_runtime_") as runtime:
            env.update(HOME=runtime, DENO_DIR=str(Path(runtime) / "deno"))
            p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        logger.error("yt-dlp timed out after %ss", timeout)
        return 124, "", "timeout"
    except Exception as e:
        logger.error("yt-dlp subprocess error: %s", type(e).__name__)
        return 1, "", str(e)


def _yt_dlp_base_args_with_cookies_attempts(settings: AppSettings) -> list[list[str]]:
    """Возвращает 1-2 варианта базовых аргументов: обычный + с cookies.txt если не попал."""
    base1 = _yt_dlp_base_args(settings)
    attempts = [base1]
    # Если файл cookies не добавляли, но есть cookies в data/cache — пробуем и его
    legacy_cookies = _paths.project_root() / "data" / "cache" / "cookies.txt"
    cfg_cookies = settings.cookies.file
    cfg_path = Path(cfg_cookies)
    if not cfg_path.is_absolute():
        cfg_path = _paths.project_root() / cfg_path
    if legacy_cookies.exists() and str(legacy_cookies.resolve()) != str(cfg_path.resolve()):
        alt = base1.copy()
        if "--cookies" in alt:
            alt[alt.index("--cookies") + 1] = str(legacy_cookies)
        else:
            alt.extend(["--cookies", str(legacy_cookies)])
        attempts.append(alt)
    #  Дедуп по строковому представлению
    seen: set[str] = set()
    uniq: list[list[str]] = []
    for a in attempts:
        key = " ".join(a)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(a)
    return uniq


def run_yt_dlp_retries(
    args: list[str], settings: AppSettings, timeout: int = 120
) -> tuple[int, str, str]:
    last_rc, last_out, last_err = 1, "", ""
    for base in _yt_dlp_base_args_with_cookies_attempts(settings):
        cmd = base + args
        env = _proxy_env(settings)
        try:
            with tempfile.TemporaryDirectory(prefix="kf_runtime_") as runtime:
                env.update(HOME=runtime, DENO_DIR=str(Path(runtime) / "deno"))
                p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
            if p.returncode in (0, -9, 137):
                return p.returncode, p.stdout, p.stderr
            last_rc, last_out, last_err = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired:
            last_rc, last_out, last_err = 124, "", "timeout"
        except Exception as e:
            last_rc, last_out, last_err = 1, "", str(e)
    return last_rc, last_out, last_err


def _coerce_published_at(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo else raw.replace(tzinfo=UTC)
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=UTC)
        except Exception:
            return None
    if isinstance(raw, str):
        s = raw.strip()
        for fmt in ("%Y%m%d", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"):
            try:
                d = datetime.strptime(s, fmt)
                return d.replace(tzinfo=UTC)
            except Exception:
                continue
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)
        except Exception:
            pass
    return None


# --- Метаданные ---


def get_video_metadata(url: str, settings: AppSettings | None = None) -> VideoMetadata | None:
    settings = settings or get_settings()
    video_id = extract_video_id(url)
    rc, out, _err = run_yt_dlp_retries(
        ["--dump-json", "--skip-download", "--no-playlist", url],
        settings,
        timeout=120,
    )
    if rc != 0:
        logger.warning("yt-dlp metadata unavailable (exit %s)", rc)
        return None
    first = (out or "").splitlines()[:1]
    if not first:
        return None
    try:
        meta = json.loads(first[0])
    except Exception as e:
        logger.error("Ошибка парсинга yt-dlp --dump-json для %s: %s", url, e)
        return None
    title = str(meta.get("title") or f"Video {video_id}").strip()
    channel_name = str(meta.get("channel") or meta.get("uploader") or "").strip()
    duration_s = meta.get("duration")
    try:
        if duration_s is not None:
            duration_s = int(duration_s)
    except Exception:
        duration_s = None
    # yt-dlp возвращает upload_date как "YYYYMMDD" или epoch timestamp
    published_raw = (
        meta.get("release_timestamp") or meta.get("timestamp") or meta.get("upload_date")
    )
    published_at = _coerce_published_at(published_raw)
    thumbnail = str(meta.get("thumbnail") or "")
    return VideoMetadata(
        url=url,
        video_id=video_id,
        title=title,
        channel_name=channel_name,
        duration_s=duration_s,
        published_at=published_at,
        thumbnail=thumbnail,
    )


@dataclass(frozen=True, slots=True)
class TranscriptCue:
    cue_index: int
    start_sec: float
    end_sec: float
    text: str


@dataclass(frozen=True, slots=True)
class CuedTranscript:
    raw: str
    format: str
    cues: tuple[TranscriptCue, ...]
    error_class: str | None = None

    @property
    def partial_success(self) -> bool:
        return bool(self.cues and self.error_class)

    @property
    def status(self) -> str:
        if self.cues:
            return "ready_with_warning" if self.error_class else "ready"
        return "no_subs"


class SubtitleFetchError(RuntimeError, ValueError):
    """A normalized fetch failure, without source URLs or raw remote diagnostics."""

    def __init__(self, error_class: str) -> None:
        self.error_class = error_class
        super().__init__(f"subtitle download/parse failed: {error_class}")


def classify_subtitle_error(returncode: int, stderr: str) -> str:
    """Classify explicit diagnostics; a nonzero exit alone never proves no subtitles."""
    if returncode in (-9, 137):
        return "child_killed"
    message = stderr.lower()
    if returncode == 124 or "timed out" in message or message.strip() == "timeout":
        return "timeout"
    for code in (429, 403):
        if re.search(rf"http(?: error)?\s+{code}\b", message):
            return f"http_{code}"
    if any(text in message for text in ("sign in", "sign-in", "login required", "http error 401")):
        return "auth_failed"
    if returncode == 0 and any(
        text in message
        for text in ("no subtitles", "no automatic captions", "no matching subtitles")
    ):
        return "no_subtitles"
    return "unknown"


def _parse_subtitle_cues(raw: str) -> tuple[TranscriptCue, ...]:
    """Read VTT/SRT timing without manufacturing timestamps from flat text."""

    def seconds(value: str) -> float:
        parts = value.replace(",", ".").split(":")
        if len(parts) not in (2, 3):
            raise ValueError("invalid subtitle timestamp")
        return float(sum(float(part) * (60**i) for i, part in enumerate(reversed(parts))))

    cues: list[TranscriptCue] = []
    previous: list[str] = []
    previous_end = 0.0
    index = 0
    for block in re.split(r"\n\s*\n", raw.replace("\r\n", "\n")):
        lines = block.splitlines()
        timing = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing is None:
            continue
        start, end = lines[timing].split("-->", 1)
        start_sec, end_sec = seconds(start.strip()), seconds(end.strip().split()[0])
        if not 0 <= start_sec < end_sec or end_sec == float("inf"):
            raise ValueError("invalid subtitle cue interval")
        text = html.unescape(re.sub(r"<[^>]+>", "", " ".join(lines[timing + 1 :])))
        words = text.split()
        overlap = 0
        for size in range(min(len(previous), len(words)) if start_sec < previous_end else 0, 0, -1):
            if previous[-size:] == words[:size]:
                overlap = size
                break
        fresh = " ".join(words[overlap:])
        if fresh:
            cues.append(TranscriptCue(index, start_sec, end_sec, fresh))
        previous = words
        previous_end = end_sec
        index += 1
    return tuple(cues)


def fetch_cued_transcript(
    url: str,
    settings: AppSettings,
    *,
    sleep_subtitles: float | None = None,
    download: Callable[..., tuple[int, str, str]] | None = None,
    one_track_at_a_time: bool = False,
) -> CuedTranscript:
    """Fetch timed subtitles only; valid local cues take precedence over exit status."""
    if sleep_subtitles is not None and (not math.isfinite(sleep_subtitles) or sleep_subtitles < 0):
        raise ValueError("sleep_subtitles must be finite and nonnegative")
    pause_args = ["--sleep-subtitles", str(sleep_subtitles)] if sleep_subtitles is not None else []
    languages = list(settings.transcription.languages) or ["en", "ru"]
    if one_track_at_a_time:
        tracks = []
        for language in languages:
            base = language.removesuffix(".*")
            if not re.fullmatch(r"[A-Za-z0-9-]+", base):
                raise ValueError("one-track mode requires literal language codes")
            tracks.extend([base + "-orig", base] if not base.endswith("-orig") else [base])
        tracks = list(dict.fromkeys(tracks))
    else:
        tracks = [",".join(languages)]
    video_id = extract_video_id(url)
    parse_failed = False
    for index, track in enumerate(tracks):
        if index and sleep_subtitles:
            time.sleep(sleep_subtitles)
        # Never mix files from separate track requests, or reuse legacy transcripts.
        with tempfile.TemporaryDirectory(prefix="kf_cues_") as tmp:
            output = str(Path(tmp) / f"{video_id}.%(ext)s")
            rc, _, stderr = (download or run_yt_dlp_retries)(
                [
                    *pause_args,
                    "--write-subs",
                    "--write-auto-subs",
                    "--sub-langs",
                    track,
                    "--sub-format",
                    "vtt/srt",
                    "--skip-download",
                    "-o",
                    output,
                    "--no-playlist",
                    url,
                ],
                settings,
                timeout=300,
            )
            classified = classify_subtitle_error(rc, stderr)
            if classified == "child_killed":
                raise SubtitleFetchError(classified)
            error_class = (
                classified if rc or classified not in ("unknown", "no_subtitles") else None
            )
            for path in sorted(Path(tmp).glob(f"{video_id}.*")):
                if path.suffix.lower() not in (".vtt", ".srt"):
                    continue
                try:
                    raw = path.read_text(encoding="utf-8")
                    cues = _parse_subtitle_cues(raw)
                    if not cues:
                        parse_failed = True
                except (UnicodeError, ValueError):
                    parse_failed = True
                    continue
                if cues:
                    warning = error_class or ("parse_error" if parse_failed else None)
                    return CuedTranscript(raw, path.suffix[1:], cues, warning)
            # A failed request never authorizes a fallback track or a no-subs result.
            if rc or error_class:
                raise SubtitleFetchError(error_class or "unknown")
    if parse_failed:
        raise SubtitleFetchError("parse_error")
    return CuedTranscript("", "vtt", (), "no_subtitles")


# --- Транскрипты ---


def _parse_vtt_text(path: Path) -> str:
    """Парсим субтитры: JSON3 → VTT → SRT/TTML.

    Парсинг без внешних зависимостей: json3 через стандартный json,
    VTT/SRT/TTML — построчным сканированием и удалением тегов.
    """
    if not path.exists():
        return ""
    suffix = path.suffix.lower()
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""
    text_lines: list[str] = []
    if suffix == ".json3" or raw.strip().startswith("{"):
        try:
            data = json.loads(raw)
            events = data.get("events") or []
            for ev in events:
                segs = ev.get("segs") or []
                for s in segs:
                    t = s.get("utf8") or ""
                    t = t.replace("\n", " ").strip()
                    if t:
                        text_lines.append(t)
            joined = " ".join(text_lines).strip()
            if joined:
                return joined
        except Exception:
            text_lines.clear()
    in_cue = False
    for line in raw.splitlines():
        s = line.rstrip()
        if not s:
            in_cue = False
            continue
        if s.startswith("WEBVTT"):
            continue
        if s.lstrip().isdigit() and suffix == ".srt":
            continue
        if "-->" in s:
            in_cue = True
            continue
        if in_cue:
            cleaned = re.sub(r"<[^>]+>", "", s).strip()
            if cleaned:
                text_lines.append(cleaned)
    return " ".join(text_lines).strip()


def _fetch_transcript_ytdlp(
    video_id: str, url: str, languages: list[str], settings: AppSettings
) -> str:
    """Скачиваем субтитры (авто + ручные) через yt-dlp и парсим.

    Предпочитаем JSON3 (он парсится надёжнее, без HTML-костылей), потом VTT, SRT, TTML.
    """
    with tempfile.TemporaryDirectory(prefix="kf_yt_") as tmp:
        tmp_path = Path(tmp)
        out_tmpl = str(tmp_path / f"{video_id}.%(ext)s")
        sub_langs = ",".join(languages) if languages else "en,ru"
        rc, _out, err = run_yt_dlp_retries(
            [
                "--write-subs",
                "--write-auto-subs",
                "--sub-langs",
                sub_langs,
                "--sub-format",
                "json3/vtt",
                "--skip-download",
                "-o",
                out_tmpl,
                "--no-playlist",
                url,
            ],
            settings,
            timeout=300,
        )
        if rc != 0:
            logger.debug("yt-dlp subs не скачаны для %s: %s", video_id, err[:200])
            return ""
        candidates = sorted(tmp_path.glob(f"{video_id}*"))
        sub_files = [
            p for p in candidates if p.suffix.lower() in (".json3", ".vtt", ".srt", ".ttml")
        ]
        # Предпочитаем JSON3 (надёжнее), потом VTT, причём оригинальные без лишних суффиксов.
        _order = {".json3": 0, ".vtt": 1, ".srt": 2, ".ttml": 3}
        sub_files.sort(key=lambda p: (_order.get(p.suffix.lower(), 9), len(p.suffixes)))
        for p in sub_files:
            text = _parse_vtt_text(p)
            if text and len(text) > 100:
                logger.info("Используем субтитры %s для %s (%d симв)", p.name, video_id, len(text))
                return text
        return ""


def fetch_transcript(
    url: str,
    settings: AppSettings | None = None,
    *,
    whisper_failed: list[bool] | None = None,
    duration_s: int | None = None,
    whisper_skipped: list[bool] | None = None,
) -> str:
    """Получаем транскрипт: только yt-dlp (JSON3/VTT/SRT).

    youtube-transcript-api удалён: с VPS IP YouTube его блокирует, да и он не умеет
    передавать cookies.txt для обхода ограничений. yt-dlp с cookies — работает везде.

    Если ничего нет — возвращаем пустую строку. Pipeline решает, что делать дальше.
    """
    settings = settings or get_settings()
    video_id = extract_video_id(url)
    languages = list(settings.transcription.languages) or ["en", "ru"]

    text = _fetch_transcript_ytdlp(video_id, url, languages, settings)
    if text and len(text) >= 100:
        logger.info("Транскрипт yt-dlp: %s (%d симв)", video_id, len(text))
        return text.strip()

    if not text.strip() and settings.transcription.fallback_to_whisper:
        if (
            duration_s is not None
            and duration_s > settings.transcription.whisper_max_duration_min * 60
        ):
            logger.warning("Whisper skipped for %s: duration %s seconds", url, duration_s)
            if whisper_skipped is not None:
                whisper_skipped.append(True)
            return ""
        try:
            from faster_whisper import WhisperModel

            with tempfile.TemporaryDirectory(prefix="kf_audio_") as tmp:
                output = str(Path(tmp) / "audio.%(ext)s")
                rc, _, err = run_yt_dlp_retries(
                    ["-x", "--audio-format", "mp3", "-o", output, "--no-playlist", url],
                    settings,
                    timeout=1800,
                )
                audio = Path(tmp) / "audio.mp3"
                if rc or not audio.is_file():
                    raise RuntimeError(f"Audio download failed: {err[:200]}")
                model = WhisperModel("tiny", device="cpu", compute_type="int8")
                segments, _ = model.transcribe(str(audio))
                text = " ".join(segment.text.strip() for segment in segments).strip()
                if not text:
                    raise RuntimeError("Whisper returned an empty transcript")
                return text
        except Exception as exc:
            logger.warning("Whisper failed for %s: %s", url, exc)
            if whisper_failed is not None:
                whisper_failed.append(True)
            return ""

    logger.info("Субтитры отсутствуют для %s", url)
    return text.strip()


# --- Сбор списка видео ---


def fetch_channel_videos(
    channel_url_or_id: str, max_videos: int, settings: AppSettings | None = None
) -> list[str]:
    settings = settings or get_settings()
    target = channel_url_or_id.strip()
    if not target.startswith("http"):
        if target.startswith("@"):
            target = f"https://www.youtube.com/{target}"
        elif target.startswith("/"):
            target = f"https://www.youtube.com{target}"
        else:
            target = f"https://www.youtube.com/c/{target}"
    _rc, out, err = run_yt_dlp_retries(
        [
            "--flat-playlist",
            "--print",
            "%(url)s",
            "--playlist-end",
            str(max_videos),
            target,
        ],
        settings,
        timeout=180,
    )
    urls: list[str] = []
    seen: set[str] = set()
    for line in (out or "").splitlines():
        u = line.strip()
        if not u.startswith("http"):
            continue
        if u in seen:
            continue
        seen.add(u)
        urls.append(u)
        if len(urls) >= max_videos:
            break
    if not urls:
        logger.warning("Не удалось получить видео с канала %s: %s", channel_url_or_id, err[:200])
    return urls[:max_videos]


def iter_channel_videos(settings: AppSettings | None = None) -> Iterator[VideoCandidate]:
    """Видео с каналов из sources.yaml (не ручные URL)."""
    settings = settings or get_settings()
    src: SourcesYaml = settings.load_sources_yaml()
    channels = list(src.youtube_channels or [])
    channels_limit = settings.processing.max_channels_per_run or len(channels)
    channels = channels[:channels_limit]
    max_per_channel = settings.processing.max_videos_per_channel or 5
    for ch in channels:
        try:
            urls = fetch_channel_videos(ch, max_per_channel, settings)
        except Exception as e:
            logger.error("Ошибка сбора канала %s: %s", ch, e)
            urls = []
        for u in urls:
            vid = extract_video_id(u)
            yield VideoCandidate(url=u, video_id=vid, source_type="channel", source_channel=ch)


def iter_manual_videos(settings: AppSettings | None = None) -> Iterator[VideoCandidate]:
    """Отдельные видео из config/manual_urls.txt."""
    settings = settings or get_settings()
    urls = settings.load_manual_urls()
    for u in urls:
        vid = extract_video_id(u)
        yield VideoCandidate(url=u, video_id=vid, source_type="manual", source_channel="")


def iter_all_videos(settings: AppSettings | None = None) -> Iterator[VideoCandidate]:
    settings = settings or get_settings()
    seen_ids: set[str] = set()
    # Сначала manual (они в приоритете — пользователь выбрал явно)
    for c in iter_manual_videos(settings):
        if c.video_id in seen_ids:
            continue
        seen_ids.add(c.video_id)
        yield c
    for c in iter_channel_videos(settings):
        if c.video_id in seen_ids:
            continue
        seen_ids.add(c.video_id)
        yield c


def dedupe_processed(candidates: Iterable[VideoCandidate]) -> list[VideoCandidate]:
    processed_shas: set[str] = _storage.load_processed()
    out: list[VideoCandidate] = []
    for c in candidates:
        sha = _storage.url_sha256(c.url)
        if sha in processed_shas:
            continue
        out.append(c)
        processed_shas.add(sha)
    logger.info("Кандидатов после dedupe: %d (processed в базе %d)", len(out), len(processed_shas))
    return out


__all__ = [
    "VideoCandidate",
    "VideoMetadata",
    "VideoWithTranscript",
    "dedupe_processed",
    "extract_video_id",
    "fetch_channel_videos",
    "fetch_transcript",
    "get_video_metadata",
    "iter_all_videos",
    "iter_channel_videos",
    "iter_manual_videos",
]
