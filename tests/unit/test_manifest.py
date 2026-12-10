"""Channel manifest contracts with mocked network and real process-lock checks."""

from __future__ import annotations

import importlib
import json
import signal
import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from textwrap import dedent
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


@contextmanager
def paused_collector(output: Path) -> Iterator[subprocess.Popen[str]]:
    script = dedent("""
        import socket
        import subprocess
        import sys
        from pathlib import Path

        source, output, descriptor, first, second, first_row, second_row = sys.argv[1:]
        sys.path.insert(0, source)
        from knowledge_factory.ingest import manifest

        with socket.socket(fileno=int(descriptor)) as marker:
            def run(command, **kwargs):
                if command[-1] == first:
                    kwargs["stdout"].write(first_row)
                    return subprocess.CompletedProcess(command, 0)
                assert command[-1] == second
                kwargs["stdout"].write(second_row)
                kwargs["stdout"].flush()
                marker.sendall(b"R")
                marker.recv(1)
                raise AssertionError("the paused collector must be killed")

            manifest.subprocess.run = run
            manifest.build_manifest([first, second], Path(output))
        """)
    parent, child = socket.socketpair()
    with parent, child:
        parent.settimeout(10)
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(Path(__file__).resolve().parents[2] / "src"),
                str(output),
                str(child.fileno()),
                CHANNEL_A,
                CHANNEL_B,
                row(),
                row("wxyzABCDEFG"),
            ],
            pass_fds=(child.fileno(),),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        child.close()
        try:
            assert parent.recv(1) == b"R"
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)


@pytest.mark.parametrize(
    "text,code,window,complete,error",
    [
        (row(), 0, None, True, None),
        ("", 0, None, True, None),
        (row(), 0, 5, False, None),
        (row(), 1, None, False, "exit_code=1"),
        (row() + "bad json\n", 0, None, False, "invalid_rows=1"),
        ("", 1, None, False, "exit_code=1"),
    ],
)
def test_fresh_scan_result_contract(monkeypatch, tmp_path, text, code, window, complete, error):
    calls = []
    fake_runner(monkeypatch, [(text, code)], calls)
    with api().scan_channel_inventory(CHANNEL_A, tmp_path, window_size=window) as result:
        assert isinstance(result, api().ScanResult)
        assert result.is_complete is complete
        assert result.window_size == window
        assert result.error == error
        assert list(result.video_ids) == (["abcdefghijk"] if text.startswith("{") else [])
        command, options = calls[0]
        assert options["pass_fds"]
        if window is None:
            assert "--playlist-end" not in command
        else:
            assert command[command.index("--playlist-end") + 1] == str(window)
    assert not list(tmp_path.glob("scan-*"))


def test_inventory_scan_is_fresh_and_serialized(monkeypatch, tmp_path):
    calls = []
    fake_runner(monkeypatch, [(row(), 0), (row("lmnopqrstuv"), 0)], calls)
    with api().scan_channel_inventory(CHANNEL_A, tmp_path) as first:
        assert list(first.video_ids) == ["abcdefghijk"]
        with (
            pytest.raises(RuntimeError, match=r"another.*collector"),
            api().scan_channel_inventory(CHANNEL_A, tmp_path),
        ):
            pytest.fail("overlapping scans must not start")
    with api().scan_channel_inventory(CHANNEL_A, tmp_path) as second:
        assert list(second.video_ids) == ["lmnopqrstuv"]
    assert len(calls) == 2
    assert api().channel_fingerprint(CHANNEL_A) == api().channel_fingerprint(CHANNEL_A)
    assert api().channel_fingerprint(CHANNEL_A) != api().channel_fingerprint(CHANNEL_B)


def test_inventory_timeout_is_incomplete(monkeypatch, tmp_path):
    def timeout(command, **options):
        options["stdout"].write(row())
        raise subprocess.TimeoutExpired(command, 1)

    monkeypatch.setattr(api().subprocess, "run", timeout)
    with api().scan_channel_inventory(CHANNEL_A, tmp_path, timeout=1) as result:
        assert not result.is_complete
        assert result.error == "timeout"
        assert list(result.video_ids) == ["abcdefghijk"]


@pytest.mark.parametrize("window", [0, -1])
def test_inventory_rejects_invalid_window(tmp_path, window):
    with (
        pytest.raises(ValueError, match="window"),
        api().scan_channel_inventory(CHANNEL_A, tmp_path, window_size=window),
    ):
        pytest.fail("invalid window accepted")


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


def test_sigkill_resume_skips_checkpointed_channel(monkeypatch: Any, tmp_path: Path) -> None:
    with paused_collector(tmp_path) as process:
        checkpoint = json.loads((tmp_path / "checkpoint.json").read_text())
        assert list(checkpoint["channels"]) == [CHANNEL_A]
        completed = checkpoint["channels"][CHANNEL_A]
        assert completed["status"] == "ok"
        artifact = tmp_path / completed["artifact"]
        original = artifact.read_bytes()
        assert original.decode() == row()
        assert [path.read_text() for path in tmp_path.glob(".*.pending")] == [row("wxyzABCDEFG")]
        assert not (tmp_path / "manifest.jsonl").exists()
        assert not (tmp_path / "report.json").exists()
        process.kill()
        assert process.wait(timeout=10) == -signal.SIGKILL

    calls: list[Any] = []
    fake_runner(monkeypatch, [(row("lmnopqrstuv"), 0)], calls)
    report = api().build_manifest([CHANNEL_A, CHANNEL_B], tmp_path)
    assert [call[0][-1] for call in calls] == [CHANNEL_B]
    assert report["complete"] is True
    assert report["channels"][0] == completed
    assert artifact.read_bytes() == original
    assert [(item["video_id"], item["channel"]) for item in records(tmp_path)] == [
        ("abcdefghijk", CHANNEL_A),
        ("lmnopqrstuv", CHANNEL_B),
    ]
    assert not list(tmp_path.glob(".*.pending"))


def test_flock_rejects_concurrent_collector(monkeypatch: Any, tmp_path: Path) -> None:
    calls: list[Any] = []
    fake_runner(monkeypatch, [(row(), 0), (row("lmnopqrstuv"), 0)], calls)
    with paused_collector(tmp_path):
        before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
        with pytest.raises(RuntimeError, match="another manifest collector is running"):
            api().build_manifest([CHANNEL_A, CHANNEL_B], tmp_path)
        assert calls == []
        assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before


def test_live_child_keeps_lock_after_collector_sigkill(monkeypatch: Any, tmp_path: Path) -> None:
    script = dedent("""
        import socket
        import subprocess
        import sys
        from pathlib import Path

        source, output, descriptor, channel = sys.argv[1:]
        sys.path.insert(0, source)
        from knowledge_factory.ingest import manifest

        original_run = subprocess.run
        def run(command, **kwargs):
            kwargs["pass_fds"] = (*kwargs.get("pass_fds", ()), int(descriptor))
            child_script = (
                "import socket, sys; "
                "s = socket.socket(fileno=int(sys.argv[1])); "
                "s.sendall(b'R'); s.recv(1); s.close()"
            )
            return original_run(
                [sys.executable, "-I", "-c", child_script, descriptor], **kwargs
            )
        manifest.subprocess.run = run
        manifest.build_manifest([channel], Path(output), timeout=20)
        """)
    parent, child = socket.socketpair()
    with parent, child:
        parent.settimeout(10)
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(Path(__file__).resolve().parents[2] / "src"),
                str(tmp_path),
                str(child.fileno()),
                CHANNEL_A,
            ],
            pass_fds=(child.fileno(),),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        child.close()
        try:
            assert parent.recv(1) == b"R"
            process.kill()
            assert process.wait(timeout=10) == -signal.SIGKILL
            calls: list[Any] = []
            fake_runner(monkeypatch, [(row(), 0)], calls)
            with pytest.raises(RuntimeError, match="another manifest collector is running"):
                api().build_manifest([CHANNEL_A], tmp_path)
            assert calls == []
        finally:
            # Release only our child; EOF confirms it has closed the socket.
            parent.sendall(b"Q")
            assert parent.recv(1) == b""
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)


def test_empty_channel_is_successful_and_resumable(monkeypatch: Any, tmp_path: Path) -> None:
    calls: list[Any] = []
    fake_runner(monkeypatch, [("", 0)], calls)
    report = api().build_manifest([CHANNEL_A], tmp_path)
    result = report["channels"][0]
    assert report["complete"] is True
    assert report["unique_videos"] == 0
    assert report["duplicate_videos"] == 0
    assert report["missing_upload_date"] == 0
    assert result["status"] == "ok"
    assert result["exit_code"] == 0
    assert result["valid_rows"] == result["invalid_rows"] == 0
    assert result["error"] is None
    assert result["timed_out"] is False
    assert (tmp_path / result["artifact"]).read_bytes() == b""
    assert (tmp_path / "manifest.jsonl").read_bytes() == b""
    assert api().build_manifest([CHANNEL_A], tmp_path)["complete"] is True
    assert len(calls) == 1


def test_spawn_oserror_is_recorded_and_processing_continues(
    monkeypatch: Any, tmp_path: Path
) -> None:
    calls: list[str] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command[-1])
        if command[-1] == CHANNEL_A:
            raise OSError("cannot spawn yt-dlp")
        kwargs["stdout"].write(row("lmnopqrstuv"))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(api().subprocess, "run", run)
    report = api().build_manifest([CHANNEL_A, CHANNEL_B], tmp_path)
    assert calls == [CHANNEL_A, CHANNEL_B]
    assert report["complete"] is False
    failed, successful = report["channels"]
    assert failed["status"] == "error"
    assert failed["exit_code"] == 127
    assert failed["error"] == "OSError"
    assert failed["timed_out"] is False
    assert failed["valid_rows"] == failed["invalid_rows"] == 0
    assert (tmp_path / failed["artifact"]).read_bytes() == b""
    assert successful["status"] == "ok"
    assert [item["channel"] for item in records(tmp_path)] == [CHANNEL_B]
    checkpoint = json.loads((tmp_path / "checkpoint.json").read_text())
    assert checkpoint["channels"][CHANNEL_A] == failed
    assert json.loads((tmp_path / "report.json").read_text()) == report


def test_cli_returns_zero_and_summary_for_complete_manifest(
    monkeypatch: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "sources.yaml"
    source.write_text(f"youtube_channels: [{CHANNEL_A}, {CHANNEL_B}]\n")
    output = tmp_path / "out"
    calls: list[Any] = []
    fake_runner(
        monkeypatch,
        [(row(), 0), (row() + row("lmnopqrstuv", upload_date=None), 0)],
        calls,
    )
    assert api().main(["--sources", str(source), "--output", str(output), "--timeout", "17"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out.splitlines()[-1]) == {
        "complete": True,
        "unique_videos": 2,
        "duplicate_videos": 1,
        "missing_upload_date": 1,
        "paid_api_cost_usd": 0,
    }
    assert [call[0][-1] for call in calls] == [CHANNEL_A, CHANNEL_B]
    assert all(call[1]["timeout"] == 17 for call in calls)
    assert json.loads((output / "report.json").read_text())["complete"] is True
    assert len(records(output)) == 2
