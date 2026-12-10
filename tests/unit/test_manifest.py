"""Channel manifest contracts; external processes are mocked."""

from __future__ import annotations

import importlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

CHANNEL_A = "https://www.youtube.com/@alpha"
CHANNEL_B = "https://www.youtube.com/channel/UCbeta/videos"


def api() -> Any:
    return importlib.import_module("knowledge_factory.ingest.manifest")


def fake_runner(monkeypatch: Any, outputs: list[tuple[str, int]], calls: list[Any]) -> None:
    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        text, code = outputs.pop(0)
        kwargs["stdout"].write(text)
        kwargs["stdout"].flush()
        return subprocess.CompletedProcess(command, code)

    monkeypatch.setattr(api().subprocess, "run", run)


def row(video_id: str = "abcdefghijk", **extra: Any) -> str:
    return (
        json.dumps({"id": video_id, "title": "Example", "upload_date": "20260919", **extra}) + "\n"
    )


def records(output: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (output / "manifest.jsonl").read_text().splitlines()]


def test_load_channels_deduplicates_and_preserves_order(tmp_path: Path) -> None:
    source = tmp_path / "sources.yaml"
    source.write_text(
        f"youtube_channels:\n- {CHANNEL_A}\n- {CHANNEL_A}\n- {CHANNEL_B}\nrss_feeds: []\n"
    )
    assert api().load_channels(source) == [CHANNEL_A, CHANNEL_B]


@pytest.mark.parametrize(
    "value",
    [
        "youtube_channels: nope",
        "youtube_channels: [https://example.com/x]",
        "youtube_channels: [123]",
        "[]",
        "youtube_channels: []",
    ],
)
def test_invalid_sources_are_rejected(tmp_path: Path, value: str) -> None:
    source = tmp_path / "sources.yaml"
    source.write_text(value)
    with pytest.raises(ValueError):
        api().load_channels(source)


def test_manifest_contract_and_null_dates(monkeypatch: Any, tmp_path: Path) -> None:
    calls: list[Any] = []
    fake_runner(monkeypatch, [(row() + row("lmnopqrstuv", title=None, upload_date=None), 0)], calls)
    report = api().build_manifest([CHANNEL_A], tmp_path)
    assert records(tmp_path) == [
        {
            "video_id": "abcdefghijk",
            "channel": CHANNEL_A,
            "title": "Example",
            "upload_date": "20260919",
        },
        {"video_id": "lmnopqrstuv", "channel": CHANNEL_A, "title": None, "upload_date": None},
    ]
    assert report["complete"] is True
    assert report["unique_videos"] == 2
    assert report["missing_upload_date"] == 1


def test_global_dedup_and_serial_channel_order(monkeypatch: Any, tmp_path: Path) -> None:
    calls: list[Any] = []
    fake_runner(monkeypatch, [(row(), 0), (row() + row("lmnopqrstuv"), 0)], calls)
    report = api().build_manifest([CHANNEL_A, CHANNEL_B], tmp_path)
    assert [call[0][-1] for call in calls] == [CHANNEL_A, CHANNEL_B]
    assert len(records(tmp_path)) == 2
    assert records(tmp_path)[0]["channel"] == CHANNEL_A
    assert report["duplicate_videos"] == 1


def test_command_is_flat_unlimited_and_does_not_inherit_secrets(
    monkeypatch: Any, tmp_path: Path
) -> None:
    calls: list[Any] = []
    monkeypatch.setenv("OPENROUTER_API_KEY", "must-not-leak")
    monkeypatch.setenv("HTTPS_PROXY", "must-not-leak")
    fake_runner(monkeypatch, [(row(), 0)], calls)
    api().build_manifest([CHANNEL_A], tmp_path, timeout=17)
    command, options = calls[0]
    for flag in (
        "-I",
        "--ignore-config",
        "--no-plugin-dirs",
        "--no-cache-dir",
        "--flat-playlist",
        "--lazy-playlist",
        "--dump-json",
        "--skip-download",
    ):
        assert flag in command
    assert "--playlist-end" not in command
    assert "--cookies" not in command
    assert options["timeout"] == 17
    assert "OPENROUTER_API_KEY" not in options["env"]
    assert "HTTPS_PROXY" not in options["env"]
    assert not options.get("shell", False)
    assert hasattr(options["stdout"], "write")


def test_partial_channel_does_not_hide_other_channels(monkeypatch: Any, tmp_path: Path) -> None:
    calls: list[Any] = []
    fake_runner(monkeypatch, [(row(), 1), (row("lmnopqrstuv"), 0)], calls)
    report = api().build_manifest([CHANNEL_A, CHANNEL_B], tmp_path)
    assert not report["complete"]
    assert [item["status"] for item in report["channels"]] == ["partial", "ok"]
    assert len(records(tmp_path)) == 2


def test_malformed_records_make_run_incomplete(monkeypatch: Any, tmp_path: Path) -> None:
    calls: list[Any] = []
    fake_runner(monkeypatch, [(row() + "not-json\n" + '{"id":"bad"}\n', 0)], calls)
    report = api().build_manifest([CHANNEL_A], tmp_path)
    assert not report["complete"]
    assert report["channels"][0]["invalid_rows"] == 2
    assert len(records(tmp_path)) == 1


def test_impossible_date_is_null(monkeypatch: Any, tmp_path: Path) -> None:
    fake_runner(monkeypatch, [(row(upload_date="20260230"), 0)], [])
    report = api().build_manifest([CHANNEL_A], tmp_path)
    assert records(tmp_path)[0]["upload_date"] is None
    assert report["missing_upload_date"] == 1


def test_timeout_is_recorded_and_processing_continues(monkeypatch: Any, tmp_path: Path) -> None:
    calls: list[str] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command[-1])
        if command[-1] == CHANNEL_A:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        kwargs["stdout"].write(row())
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(api().subprocess, "run", run)
    report = api().build_manifest([CHANNEL_A, CHANNEL_B], tmp_path)
    assert calls == [CHANNEL_A, CHANNEL_B]
    assert not report["complete"]
    assert report["channels"][0]["timed_out"] is True
    assert report["channels"][0]["status"] == "error"


def test_resume_skips_success_and_retries_partial(monkeypatch: Any, tmp_path: Path) -> None:
    calls: list[Any] = []
    fake_runner(monkeypatch, [(row(), 0), (row("lmnopqrstuv"), 1)], calls)
    api().build_manifest([CHANNEL_A, CHANNEL_B], tmp_path)
    fake_runner(monkeypatch, [(row("lmnopqrstuv"), 0)], calls)
    report = api().build_manifest([CHANNEL_A, CHANNEL_B], tmp_path)
    assert len(calls) == 3
    assert calls[-1][0][-1] == CHANNEL_B
    assert report["complete"]
    assert len(records(tmp_path)) == 2


def test_changed_source_list_cannot_reuse_checkpoint(monkeypatch: Any, tmp_path: Path) -> None:
    fake_runner(monkeypatch, [(row(), 0)], [])
    api().build_manifest([CHANNEL_A], tmp_path)
    with pytest.raises(ValueError, match=r"source|fingerprint"):
        api().build_manifest([CHANNEL_B], tmp_path)


def test_corrupted_channel_artifact_is_refetched(monkeypatch: Any, tmp_path: Path) -> None:
    calls: list[Any] = []
    fake_runner(monkeypatch, [(row(), 0)], calls)
    report = api().build_manifest([CHANNEL_A], tmp_path)
    (tmp_path / report["channels"][0]["artifact"]).write_text("corrupt\n")
    fake_runner(monkeypatch, [(row(), 0)], calls)
    assert api().build_manifest([CHANNEL_A], tmp_path)["complete"]
    assert len(calls) == 2


def test_cli_returns_nonzero_for_incomplete_manifest(monkeypatch: Any, tmp_path: Path) -> None:
    source = tmp_path / "sources.yaml"
    source.write_text(f"youtube_channels: [{CHANNEL_A}]\n")
    fake_runner(monkeypatch, [("", 1)], [])
    assert api().main(["--sources", str(source), "--output", str(tmp_path / "out")]) == 1


def test_timeout_must_be_positive(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        api().build_manifest([CHANNEL_A], tmp_path, timeout=0)
