from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from knowledge_factory.core.config import AppSettings, LlmSettings
from knowledge_factory.core.llm import LlmClient
from knowledge_factory.ingest import youtube


def test_llm_switches_model(monkeypatch):
    settings = AppSettings(
        OPENROUTER_API_KEY="test",
        llm=LlmSettings(
            chat_model="first",
            fallback_models=["second"],
            max_retries=1,
            retry_backoff_s=0,
        ),
    )
    client = LlmClient(settings)
    client._throttle = lambda: None
    create = MagicMock(
        side_effect=[
            RuntimeError("fail"),
            RuntimeError("fail"),
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="answer"))]),
        ]
    )
    monkeypatch.setattr(client.client.chat.completions, "create", create)
    assert client.chat("prompt") == "answer"
    assert [call.kwargs["model"] for call in create.call_args_list] == ["first", "first", "second"]


def test_whisper_download_and_cleanup(monkeypatch):
    settings = AppSettings(transcription={"fallback_to_whisper": True})
    monkeypatch.setattr(youtube, "_fetch_transcript_ytdlp", lambda *args: "")
    paths = []

    def download(args, settings, timeout):
        path = Path(args[args.index("-o") + 1].replace("%(ext)s", "mp3"))
        paths.append(path)
        path.write_text("audio")
        return 0, "", ""

    model = MagicMock()
    model.transcribe.return_value = ([SimpleNamespace(text=" words ")], None)
    monkeypatch.setattr(youtube, "run_yt_dlp_retries", download)
    monkeypatch.setitem(
        sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=MagicMock(return_value=model))
    )
    assert youtube.fetch_transcript("https://youtu.be/abcdef12345", settings) == "words"
    assert not paths[0].exists()


def test_whisper_failure_returns_empty(monkeypatch):
    settings = AppSettings(transcription={"fallback_to_whisper": True})
    monkeypatch.setattr(youtube, "_fetch_transcript_ytdlp", lambda *args: "")
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=MagicMock()))
    monkeypatch.setattr(youtube, "run_yt_dlp_retries", lambda *args, **kwargs: (1, "", "failed"))
    failed: list[bool] = []
    assert (
        youtube.fetch_transcript("https://youtu.be/abcdef12345", settings, whisper_failed=failed)
        == ""
    )
    assert failed == [True]


def test_whisper_skips_long_video(monkeypatch):
    from knowledge_factory.core.config import AppSettings
    from knowledge_factory.ingest import youtube

    monkeypatch.setattr(youtube, "_fetch_transcript_ytdlp", lambda *args: "")
    skipped = []
    settings = AppSettings(transcription={"fallback_to_whisper": True})
    assert (
        youtube.fetch_transcript(
            "https://youtube.com/watch?v=abc", settings, duration_s=2700, whisper_skipped=skipped
        )
        == ""
    )
    assert skipped == [True]
