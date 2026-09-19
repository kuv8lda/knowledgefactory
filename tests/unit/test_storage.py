"""Тесты core.storage: JSON/JSONL, транскрипты, состояние."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from knowledge_factory.core import storage


def test_url_sha256_deterministic() -> None:
    a = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    b = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert storage.url_sha256(a) == storage.url_sha256(b)
    assert storage.url_sha256(a) == storage.url_sha256(a)


def test_url_sha256_distinct() -> None:
    assert storage.url_sha256("a") != storage.url_sha256("b")


def test_append_jsonl_round_trip(tmp_path: Path) -> None:
    p = tmp_path / "x.jsonl"
    rows = [
        {"i": 1, "s": "a"},
        {"i": 2, "s": "b"},
        {"i": 3, "s": "v"},
    ]
    for r in rows:
        storage.append_jsonl(p, r)
    got = storage.load_jsonl(p)
    assert got == rows


def test_mark_and_load_processed(tmp_path: Path, monkeypatch: Any) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    target = state_dir / "processed_urls.jsonl"
    monkeypatch.setattr(storage._paths, "processed_urls_file", lambda: target)  # noqa: SLF001

    url = "https://example.com/video1"
    sha = storage.url_sha256(url)
    storage.mark_processed(url, sha=sha, meta={"video_id": "abc123"})

    processed = storage.load_processed()
    assert sha in processed


def test_add_no_subtitle_round_trip(tmp_path: Path, monkeypatch: Any) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    target = state_dir / "no_subtitles.jsonl"
    monkeypatch.setattr(storage._paths, "no_subtitles_file", lambda: target)  # noqa: SLF001

    url = "https://example.com/no-subs"
    storage.add_no_subtitle(url, channel="Ch1", title="T1", reason="no_subtitles")

    rows = storage.load_no_subtitles()
    assert any(r.get("url") == url for r in rows)


def test_remove_no_subtitle(tmp_path: Path, monkeypatch: Any) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    target = state_dir / "no_subtitles.jsonl"
    monkeypatch.setattr(storage._paths, "no_subtitles_file", lambda: target)  # noqa: SLF001

    url1 = "https://example.com/a"
    url2 = "https://example.com/b"
    storage.add_no_subtitle(url1)
    storage.add_no_subtitle(url2)
    assert len(storage.load_no_subtitles()) == 2

    storage.remove_no_subtitle(url1)
    rows = storage.load_no_subtitles()
    assert len(rows) == 1
    assert rows[0].get("url") == url2


def test_save_and_load_transcript_round_trip(tmp_path: Path, monkeypatch: Any) -> None:
    tr_dir = tmp_path / "transcripts"
    tr_dir.mkdir()
    monkeypatch.setattr(storage._paths, "transcripts_dir", lambda: tr_dir)  # noqa: SLF001

    video_id = "abc123"
    data = {
        "url": "https://example.com/watch?v=abc123",
        "title": "Тестовое видео",
        "channel_name": "Канал Тест",
        "duration_s": 1234,
        "published_at": "2026-09-19T10:00:00+00:00",
        "transcript": "Привет мир. Это тест транскрипта.",
    }
    storage.save_transcript(
        video_id,
        data["transcript"],
        url=data["url"],
        title=data["title"],
        channel_name=data["channel_name"],
        duration_s=data["duration_s"],
        published_at=data["published_at"],
        meta={"source_type": "youtube", "source_channel": "Ch"},
    )

    loaded = storage.load_transcript(video_id)
    assert loaded is not None
    assert loaded["url"] == data["url"]
    assert loaded["video_id"] == video_id
    assert loaded["title"] == data["title"]
    assert loaded["channel_name"] == data["channel_name"]
    assert loaded["duration_s"] == data["duration_s"]
    assert loaded["published_at"] == data["published_at"]
    assert loaded["transcript"] == data["transcript"]
    assert loaded["source_type"] == "youtube"
    assert loaded["source_channel"] == "Ch"
