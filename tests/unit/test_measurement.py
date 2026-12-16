"""Offline contracts for the bounded Sprint 1 measurement tool."""

import hashlib
import importlib
import json
from decimal import Decimal

import pytest

from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.ingest import youtube


def api():
    return importlib.import_module("knowledge_factory.measurement")


def manifest(tmp_path, ids):
    path = tmp_path / "manifest.jsonl"
    path.write_text("".join(json.dumps({"video_id": v}) + "\n" for v in ids))
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps({"manifest_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    )
    return path, report


def test_sample_is_reproducible_unique_and_hash_bound(tmp_path):
    m = api()
    ids = [f"v{i:010d}" for i in range(600)]
    path, report = manifest(tmp_path, ids + ids[:20])
    selected = m.select_sample(path, report, size=500, seed="sprint1")
    path2, report2 = manifest(tmp_path, list(reversed(ids)))
    assert selected == m.select_sample(path2, report2, size=500, seed="sprint1")
    assert len(set(selected)) == 500
    path2.write_text(path2.read_text() + "\n")
    with pytest.raises(ValueError, match="hash"):
        m.select_sample(path2, report2, size=500, seed="sprint1")


def test_sample_rejects_insufficient_and_invalid_input(tmp_path):
    m = api()
    path, report = manifest(tmp_path, ["abcdefghijk"])
    with pytest.raises(ValueError):
        m.select_sample(path, report, size=500, seed="x")
    path, report = manifest(tmp_path, ["not-an-id"])
    with pytest.raises(ValueError):
        m.select_sample(path, report, size=1, seed="x")


def test_fetch_classification_resume_and_real_storage(tmp_path):
    m = api()
    ids = [f"v{i:010d}" for i in range(500)]
    calls = []
    ticks = iter(range(10000))

    def fetch(url):
        calls.append(url)
        index = int(url[-10:])
        if index % 5 == 0:
            raise RuntimeError("private URL must not appear in summary")
        if index % 5 == 1:
            return youtube.CuedTranscript("", "vtt", ())
        return youtube.CuedTranscript(
            "WEBVTT raw", "vtt", (youtube.TranscriptCue(0, 0, 2, "words"),)
        )

    result = m.measure_fetch(tmp_path, ids, fetcher=fetch, clock=lambda: next(ticks))
    assert result["attempted"] == 500
    assert (result["ready"], result["no_subs"], result["errors"]) == (300, 100, 100)
    assert result["attempt_seconds"] == 500
    assert "private URL" not in json.dumps(result)
    assert len(calls) == 500
    resumed = m.measure_fetch(tmp_path, ids, fetcher=fetch, clock=lambda: next(ticks))
    assert len(calls) == 500
    assert resumed["attempted"] == 500
    with SQLiteStore(tmp_path / "queue.sqlite3") as store:
        assert store.count() == 500
        assert store.connection.execute("SELECT count(*) FROM cues").fetchone()[0] == 300
        assert (
            store.connection.execute(
                "SELECT count(*) FROM queue WHERE lease_owner IS NOT NULL"
            ).fetchone()[0]
            == 0
        )
    assert result["storage_live"]["total_bytes"] > 0
    assert result["storage_closed"]["db_bytes"] > 0
    assert result["cues"] == 300
    assert result["projected_50k_seconds"] is None


def test_resume_rejects_different_sample(tmp_path):
    m = api()

    def empty(_):
        return youtube.CuedTranscript("", "vtt", ())

    m.measure_fetch(tmp_path, ["abcdefghijk"], fetcher=empty)
    with pytest.raises(ValueError, match="sample"):
        m.measure_fetch(tmp_path, ["ABCDEFGHIJK"], fetcher=empty)


def test_cost_is_decimal_and_unknown_is_not_zero():
    m = api()
    assert m.embedding_cost(1500000, Decimal("0.02")) == Decimal("0.03")
    assert m.embedding_cost(None, Decimal("0.02")) is None
    with pytest.raises(ValueError):
        m.embedding_cost(-1, Decimal("0.02"))
    with pytest.raises(ValueError):
        m.embedding_cost(1, Decimal("NaN"))


def test_resource_margin_and_missing_cgroup(tmp_path):
    m = api()
    with pytest.raises(RuntimeError, match="cgroup"):
        m.resources(tmp_path)
    for name, value in {
        "memory.peak": "1001",
        "memory.current": "900",
        "memory.swap.current": "0",
        "memory.max": "2147483648",
        "memory.swap.max": "4294967296",
        "cpu.max": "100000 100000",
        "memory.events": "oom 0\noom_kill 0\n",
    }.items():
        (tmp_path / name).write_text(value)
    result = m.resources(tmp_path)
    assert result["cgroup_peak_bytes"] == 1001
    assert result["candidate_memory_max_bytes"] == 1202
    assert result["candidate_memory_high_bytes"] == 1081
    assert result["production_limit_verified"] is False


def test_verified_sample_rejects_changed_ids(tmp_path):
    m = api()
    path, report = manifest(tmp_path, [f"v{i:010d}" for i in range(600)])
    ids = m.select_sample(path, report, size=500, seed="s")
    sample = tmp_path / "sample.json"
    sample.write_text(
        json.dumps({"video_ids": ids, "seed": "s", "manifest_sha256": m.digest(path)})
    )
    assert m.verify_sample(sample, path, report) == ids
    sample.write_text(
        json.dumps(
            {"video_ids": list(reversed(ids)), "seed": "s", "manifest_sha256": m.digest(path)}
        )
    )
    with pytest.raises(ValueError, match="provenance"):
        m.verify_sample(sample, path, report)


def test_isolated_download_never_inherits_settings_secrets(monkeypatch):
    m = api()
    from types import SimpleNamespace

    from knowledge_factory.core.config import AppSettings

    calls = []
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-unit-test-key")
    monkeypatch.setenv("HTTPS_PROXY", "fake-unit-test-proxy")

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(m.subprocess, "run", run)
    assert m.isolated_download(["--skip-download"], AppSettings.model_construct(), 300)[0] == 0
    command, kwargs = calls[0]
    assert "--ignore-config" in command
    assert "-I" in command
    assert "--cookies" not in command
    assert "OPENROUTER_API_KEY" not in kwargs["env"]
    assert "HTTPS_PROXY" not in kwargs["env"]


@pytest.mark.parametrize("timed_out", [False, True])
def test_isolated_download_saves_private_diagnostics(tmp_path, monkeypatch, timed_out):
    from types import SimpleNamespace

    m = api()

    def run(*args, **kwargs):
        assert kwargs["cwd"] == "/tmp"
        if timed_out:
            raise m.subprocess.TimeoutExpired(args[0], 300, stderr=b"partial stderr")
        return SimpleNamespace(returncode=1, stdout="private stdout", stderr="HTTP Error 429")

    monkeypatch.setattr(m.subprocess, "run", run)
    result = m.isolated_download([], None, 300, diagnostic_directory=tmp_path)
    assert result[0] == (124 if timed_out else 1)
    attempt = next(tmp_path.glob("request-*"))
    assert (attempt / "stderr.log").read_text() == result[2]
    assert json.loads((attempt / "result.json").read_text())["returncode"] == result[0]
    assert attempt.stat().st_mode & 0o777 == 0o700
    assert (attempt / "stderr.log").stat().st_mode & 0o777 == 0o600


def test_interrupted_measurement_is_not_refetched(tmp_path):
    m = api()
    calls = []

    def killed(url):
        calls.append(url)
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        m.measure_fetch(tmp_path, ["abcdefghijk"], fetcher=killed)
    with pytest.raises(RuntimeError, match="interrupted"):
        m.measure_fetch(tmp_path, ["abcdefghijk"], fetcher=killed)
    assert len(calls) == 1


def test_cluster_uses_real_single_threaded_fit_and_checks_provenance(tmp_path):
    import numpy as np

    m = api()
    matrix = tmp_path / "matrix.npy"
    np.save(matrix, np.random.default_rng(42).normal(size=(20, 8)).astype("float32"))
    provenance = matrix.with_suffix(".provenance.json")
    provenance.write_text(
        json.dumps(
            {"matrix_sha256": m.digest(matrix), "video_ids": [f"v{i:010d}" for i in range(20)]}
        )
    )
    result = m.cluster_file(matrix, synthetic=False)
    assert result["rows"] == 20
    assert result["synthetic"] is False
    assert result["resources"]["cgroup_peak_bytes"] > 0
    provenance.write_text(
        json.dumps({"matrix_sha256": m.digest(matrix), "video_ids": ["abcdefghijk"] * 20})
    )
    with pytest.raises(ValueError, match="unique"):
        m.cluster_file(matrix, synthetic=False)
    np.save(matrix, np.full((20, 8), float("nan")))
    with pytest.raises(ValueError, match="finite"):
        m.cluster_file(matrix, synthetic=True)


def test_measurement_lock_rejects_second_worker(tmp_path):
    import fcntl

    m = api()
    with (tmp_path / "measurement.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="already running"):
            m.measure_fetch(
                tmp_path, ["abcdefghijk"], fetcher=lambda _: pytest.fail("must not fetch")
            )


def test_invalid_cues_leave_interrupted_measurement_not_false_success(tmp_path):
    m = api()

    def invalid(_):
        return youtube.CuedTranscript("bad", "vtt", (youtube.TranscriptCue(0, 2, 1, "bad"),))

    with pytest.raises(Exception, match="CHECK constraint"):
        m.measure_fetch(tmp_path, ["abcdefghijk"], fetcher=invalid)
    with pytest.raises(RuntimeError, match="interrupted"):
        m.measure_fetch(tmp_path, ["abcdefghijk"], fetcher=invalid)


def test_cli_sample_fetch_and_resources_are_private(tmp_path, monkeypatch, capsys):
    m = api()
    from knowledge_factory.core import config

    path, report = manifest(tmp_path, [f"v{i:010d}" for i in range(500)])
    sample = tmp_path / "sample.json"
    assert (
        m.main(
            ["sample", "--manifest", str(path), "--report", str(report), "--output", str(sample)]
        )
        == 0
    )

    def fetch(url, settings, **kwargs):
        assert kwargs["download"].func is m.isolated_download
        assert kwargs["one_track_at_a_time"] is True
        assert settings.transcription.fallback == "skip"
        return youtube.CuedTranscript("", "vtt", ())

    monkeypatch.setattr(youtube, "fetch_cued_transcript", fetch)
    monkeypatch.setattr(config, "get_settings", lambda: pytest.fail("must not load settings"))
    output = tmp_path / "fetch"
    assert (
        m.main(
            [
                "fetch",
                "--live",
                "--manifest",
                str(path),
                "--report",
                str(report),
                "--sample",
                str(sample),
                "--output",
                str(output),
                "--inter-video-seconds",
                "0",
            ]
        )
        == 0
    )
    result = json.loads((output / "fetch-summary.json").read_text())
    assert result["no_subs"] == 500
    assert result["sample_sha256"] == m.digest(sample)
    assert m.main(["resources"]) == 0
    assert "v0000000000" not in capsys.readouterr().out
    assert sample.stat().st_mode & 0o777 == 0o600


def test_cued_fetch_passes_subtitle_pause_and_rejects_invalid(monkeypatch):

    from knowledge_factory.core.config import AppSettings

    calls = []

    def run(args, settings, timeout):
        calls.append(args)
        return 0, "", ""

    monkeypatch.setattr(youtube, "run_yt_dlp_retries", run)
    settings = AppSettings.model_construct()
    youtube.fetch_cued_transcript("abcdefghijk", settings, sleep_subtitles=3.0)
    assert calls[0][calls[0].index("--sleep-subtitles") + 1] == "3.0"
    for value in [-1, float("nan"), float("inf")]:
        with pytest.raises(ValueError):
            youtube.fetch_cued_transcript("abcdefghijk", settings, sleep_subtitles=value)
