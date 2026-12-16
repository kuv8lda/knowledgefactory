from unittest.mock import Mock

from knowledge_factory import __main__ as cli
from knowledge_factory.core import storage
from knowledge_factory.core.config import AppSettings
from knowledge_factory.ingest import rss, youtube


def test_rss_excludes_processed_youtube_url(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("knowledge_factory.core.paths.state_dir", lambda: tmp_path)
    url = "https://youtube.com/watch?v=abcdefghijk"
    storage.mark_processed(url)
    monkeypatch.setattr(cli, "_iter_videos_for_run", lambda *args, **kwargs: iter(()))
    monkeypatch.setattr(
        rss,
        "iter_rss_items",
        lambda settings: iter(
            [
                rss.RssItem(url=url, title="duplicate", text="text " * 30),
            ]
        ),
    )
    settings = AppSettings(sources={"rss_enabled": True}, OPENROUTER_API_KEY="")
    assert cli._run_pipeline_full(settings, dry_run=True) == 0
    assert "[ANNOTATED]" not in capsys.readouterr().out


def test_disabled_rss_is_not_called(monkeypatch, tmp_path):
    monkeypatch.setattr("knowledge_factory.core.paths.state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_iter_videos_for_run", lambda *args, **kwargs: iter(()))
    fetch = Mock(side_effect=AssertionError("RSS must not be called"))
    monkeypatch.setattr(rss, "iter_rss_items", fetch)
    settings = AppSettings(sources={"rss_enabled": False}, rss={"enabled": True})
    assert cli._run_pipeline_full(settings, dry_run=True) == 0
    fetch.assert_not_called()


def test_long_whisper_records_reason(monkeypatch, tmp_path):
    monkeypatch.setattr("knowledge_factory.core.paths.state_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "_setup_logger_if_needed", lambda settings: None)
    monkeypatch.setattr(storage, "load_transcript", lambda video_id: None)
    url = "https://youtube.com/watch?v=abcdefghijk"
    candidate = youtube.VideoCandidate(url, "abcdefghijk", "manual")
    metadata = youtube.VideoMetadata(url, candidate.video_id, "long", duration_s=2700)
    monkeypatch.setattr(youtube, "iter_all_videos", lambda settings: iter([candidate]))
    monkeypatch.setattr(youtube, "get_video_metadata", lambda *args: metadata)
    monkeypatch.setattr(youtube, "_fetch_transcript_ytdlp", lambda *args: "")
    download = Mock(side_effect=AssertionError("Whisper must not run"))
    monkeypatch.setattr(youtube, "run_yt_dlp_retries", download)
    settings = AppSettings(transcription={"fallback_to_whisper": True})
    assert cli._run_pipeline_full(settings, dry_run=False) == 0
    assert storage.load_no_subtitles()[0]["reason"] == "whisper_skipped_too_long"
    download.assert_not_called()
