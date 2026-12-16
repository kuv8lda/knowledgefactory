"""Bounded, opt-in Sprint 1 measurements; never run the production pipeline."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import heapq
import json
import math
import os
import re
import resource
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import asdict
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any

from .core.sqlite_store import SQLiteStore
from .ingest.youtube import CuedTranscript


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def select_sample(manifest: Path, report: Path, *, size: int, seed: str) -> list[str]:
    """Deterministic bottom-k hash sample, independent of manifest row order."""
    if size < 1 or digest(manifest) != json.loads(report.read_text())["manifest_sha256"]:
        raise ValueError("invalid sample size or manifest hash mismatch")
    # Keep only selected IDs: duplicate rows cannot change bottom-k membership.
    chosen: dict[str, int] = {}
    heap: list[tuple[int, str]] = []
    with manifest.open() as stream:
        for line in stream:
            video_id = json.loads(line)["video_id"]
            if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                raise ValueError("invalid video ID in manifest")
            score = int.from_bytes(hashlib.sha256(f"{seed}\0{video_id}".encode()).digest())
            if video_id in chosen:
                continue
            if len(chosen) < size:
                chosen[video_id] = score
                heapq.heappush(heap, (-score, video_id))
            elif (score, video_id) < (-heap[0][0], heap[0][1]):
                _, removed = heapq.heapreplace(heap, (-score, video_id))
                del chosen[removed]
                chosen[video_id] = score
    if len(chosen) != size:
        raise ValueError("insufficient unique videos for sample")
    return sorted(chosen, key=lambda value: (chosen[value], value))


def verify_sample(sample: Path, manifest: Path, report: Path) -> list[str]:
    value = json.loads(sample.read_text())
    expected = select_sample(manifest, report, size=500, seed=value["seed"])
    if value["manifest_sha256"] != digest(manifest) or value["video_ids"] != expected:
        raise ValueError("sample provenance mismatch")
    return expected


def isolated_download(
    args: list[str],
    settings: Any,
    timeout: int,
    *,
    diagnostic_directory: Path | None = None,
) -> tuple[int, str, str]:
    """No cookies/config discovery and no credential-bearing inherited environment."""
    environment = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": "/nonexistent",
        "LANG": "C.UTF-8",
    }
    command = [
        sys.executable,
        "-I",
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--no-cache-dir",
        "--js-runtimes",
        "deno",
        "--verbose",
        "--sleep-requests",
        "2.0",
        *args,
    ]
    attempt = None
    if diagnostic_directory is not None:
        diagnostic_directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        attempt = Path(tempfile.mkdtemp(prefix="request-", dir=diagnostic_directory))
        save_json(attempt / "intent.json", {"command": command, "started_unix": time.time()})
    try:
        process = subprocess.run(
            command,
            env=environment,
            timeout=timeout,
            capture_output=True,
            text=True,
            cwd="/tmp",
            check=False,
        )
        result = process.returncode, process.stdout, process.stderr
    except subprocess.TimeoutExpired as error:
        stderr = error.stderr or b""
        result = 124, "", stderr.decode(errors="replace") if isinstance(stderr, bytes) else stderr
    if attempt is not None:
        for name, text in (("stdout.log", result[1]), ("stderr.log", result[2])):
            with (attempt / name).open("w") as stream:
                os.chmod(attempt / name, 0o600)
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
        save_json(attempt / "result.json", {"returncode": result[0], "finished_unix": time.time()})
    return result


def save_json(path: Path, value: Any) -> None:
    """Publish a private checkpoint atomically in the same filesystem."""
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w") as stream:
        os.chmod(temporary, 0o600)
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def storage_snapshot(path: Path) -> dict[str, int]:
    values = {}
    for label, suffix in (("db", ""), ("wal", "-wal"), ("shm", "-shm")):
        file = Path(str(path) + suffix)
        values[f"{label}_bytes"] = file.stat().st_size if file.exists() else 0
    values["total_bytes"] = sum(values.values())
    return values


def embedding_cost(tokens: int | None, usd_per_million: Decimal) -> Decimal | None:
    if (
        not usd_per_million.is_finite()
        or usd_per_million < 0
        or (tokens is not None and tokens < 0)
    ):
        raise ValueError("tokens and price must be finite and nonnegative")
    return None if tokens is None else Decimal(tokens) * usd_per_million / Decimal(1_000_000)


def resources(root: Path = Path("/sys/fs/cgroup")) -> dict[str, Any]:
    """Kernel lifetime peaks; use a fresh container for each measured stage."""
    try:
        peak = int((root / "memory.peak").read_text())
        events = dict(line.split() for line in (root / "memory.events").read_text().splitlines())
        values = {
            name: (root / name).read_text().strip()
            for name in (
                "memory.current",
                "memory.swap.current",
                "memory.max",
                "memory.swap.max",
                "cpu.max",
            )
        }
    except (OSError, ValueError) as error:
        raise RuntimeError("required cgroup v2 measurement unavailable") from error
    limit = (peak * 120 + 99) // 100
    return {
        "python_peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024,
        "child_peak_rss_bytes": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * 1024,
        "cgroup_peak_bytes": peak,
        "cgroup": values,
        "memory_events": {key: int(value) for key, value in events.items()},
        "candidate_memory_max_bytes": limit,
        "candidate_memory_high_bytes": limit * 90 // 100,
        "production_limit_verified": False,
    }


def measure_fetch(
    output: Path,
    ids: Sequence[str],
    *,
    fetcher: Callable[[str], CuedTranscript],
    clock: Callable[[], float] = time.monotonic,
    inter_video_seconds: float = 0,
) -> dict[str, Any]:
    """One first-pass attempt per ID. Ambiguous interrupted runs require inspection."""
    if not math.isfinite(inter_video_seconds) or inter_video_seconds < 0:
        raise ValueError("inter-video pause must be finite and nonnegative")
    if not ids or len(ids) != len(set(ids)) or len(ids) > 500:
        raise ValueError("sample must contain 1..500 unique videos")
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(output, 0o700)
    with (output / "measurement.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("measurement already running") from error
        return _fetch_locked(output, ids, fetcher, clock, inter_video_seconds)


def _fetch_locked(
    output: Path,
    ids: Sequence[str],
    fetcher: Callable[[str], CuedTranscript],
    clock: Callable[[], float],
    inter_video_seconds: float,
) -> dict[str, Any]:
    identity = hashlib.sha256(json.dumps(list(ids)).encode()).hexdigest()
    meta = output / "sample-identity.json"
    if meta.exists() and json.loads(meta.read_text())["sha256"] != identity:
        raise ValueError("sample differs from existing run")
    save_json(meta, {"sha256": identity, "size": len(ids)})
    queue_path = output / "queue.sqlite3"
    with (
        closing(sqlite3.connect(output / "metrics.sqlite3")) as metrics,
        SQLiteStore(queue_path) as store,
    ):
        metrics.execute("PRAGMA synchronous=FULL")
        metrics.execute(
            "CREATE TABLE IF NOT EXISTS attempts (video_id TEXT PRIMARY KEY, status TEXT NOT NULL, elapsed REAL, error_class TEXT)"
        )
        if "error_class" not in {row[1] for row in metrics.execute("PRAGMA table_info(attempts)")}:
            metrics.execute("ALTER TABLE attempts ADD COLUMN error_class TEXT")
        metrics.commit()
        for video_id in ids:
            store.enqueue(video_id)
        # Do not repeat a network call merely to recover missing measurement data.
        if metrics.execute("SELECT 1 FROM attempts WHERE status='started'").fetchone():
            raise RuntimeError("interrupted measurement; inspect before resuming")
        while claim := store.claim("sprint1-measurement", status="pending"):
            with metrics:
                metrics.execute(
                    "INSERT INTO attempts(video_id,status) VALUES (?, 'started')", (claim.video_id,)
                )
            started = clock()
            error_class = None
            try:
                transcript = fetcher(f"https://www.youtube.com/watch?v={claim.video_id}")
            except Exception as error:
                elapsed = clock() - started
                error_class = getattr(error, "error_class", "unknown")
                store.retry(claim, type(error).__name__, max_retries=1, error_class=error_class)
                status = "error"
            else:
                elapsed = clock() - started
                status = transcript.status
                error_class = transcript.error_class
                payload = {
                    "transcript_sha256": hashlib.sha256(transcript.raw.encode()).hexdigest(),
                    "raw_subtitles": transcript.raw,
                    "subtitle_format": transcript.format,
                    "transcript_status": status,
                    "error_class": error_class,
                    "partial_success": transcript.partial_success,
                }
                store.checkpoint_fetch(claim, payload, [asdict(cue) for cue in transcript.cues])
                del transcript, payload
            with metrics:
                metrics.execute(
                    "UPDATE attempts SET status=?, elapsed=?, error_class=? WHERE video_id=?",
                    (status, elapsed, error_class, claim.video_id),
                )
            completed = metrics.execute("SELECT count(*) FROM attempts").fetchone()[0]
            print(
                json.dumps(
                    {
                        "completed": completed,
                        "sample_size": len(ids),
                        "status": status,
                        "error_class": error_class,
                    }
                ),
                flush=True,
            )
            if inter_video_seconds and completed < len(ids):
                # Sleep only after releasing the step lease, never inside a write transaction.
                time.sleep(
                    max(inter_video_seconds, 60)
                    if error_class == "http_429"
                    else inter_video_seconds
                )
        rows = metrics.execute("SELECT status, elapsed, error_class FROM attempts").fetchall()
        counts = {
            status: sum(row[0] == status for row in rows)
            for status in ("ready", "ready_with_warning", "no_subs", "error")
        }
        error_classes = {
            name: sum(row[2] == name for row in rows)
            for name in sorted({row[2] for row in rows if row[2]})
        }
        elapsed_total = sum(row[1] for row in rows)
        latencies = sorted(row[1] for row in rows)
        cue_count = store.connection.execute("SELECT count(*) FROM cues").fetchone()[0]
        # dbstat measures allocated pages of the cue table and its primary-key index.
        cue_pages = store.connection.execute(
            "SELECT coalesce(sum(pgsize),0) FROM dbstat WHERE name='cues' OR name LIKE 'sqlite_autoindex_cues_%'"
        ).fetchone()[0]
        live = storage_snapshot(queue_path)
        store.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    closed = storage_snapshot(queue_path)
    attempted = len(rows)
    return {
        "sample_size": len(ids),
        "attempted": attempted,
        "unattempted": len(ids) - attempted,
        "ready": counts["ready"],
        "ready_with_warning": counts["ready_with_warning"],
        "usable_ready": counts["ready"] + counts["ready_with_warning"],
        "partial_success": counts["ready_with_warning"],
        "error_classes": error_classes,
        "no_subs": counts["no_subs"],
        "errors": counts["error"],
        "attempt_seconds": elapsed_total,
        "p50_seconds": latencies[math.ceil(attempted * 0.5) - 1] if attempted else None,
        "p95_seconds": latencies[math.ceil(attempted * 0.95) - 1] if attempted else None,
        "projected_50k_seconds": None,  # Rate limits and deliberate pauses prevent linear extrapolation.
        "cues": cue_count,
        "cue_table_and_index_bytes": cue_pages,
        "storage_live": live,
        "storage_closed": closed,
        "projected_50k_db_bytes": closed["db_bytes"] * 50000 / attempted if attempted else None,
        "embedding_cost_usd": None,
        "hdbscan": "not_measured",
    }


def cluster_file(matrix_path: Path, *, synthetic: bool) -> dict[str, Any]:
    """Local HDBSCAN only; a synthetic stress test is never genuine corpus evidence."""
    import numpy as np
    from sklearn.cluster import HDBSCAN

    matrix = np.load(matrix_path, allow_pickle=False)
    if matrix.ndim != 2 or len(matrix) < 5 or not np.isfinite(matrix).all():
        raise ValueError("finite 2D matrix with at least five rows required")
    if not synthetic:
        provenance = json.loads(matrix_path.with_suffix(".provenance.json").read_text())
        if provenance["matrix_sha256"] != digest(matrix_path):
            raise ValueError("matrix provenance hash mismatch")
        ids = provenance["video_ids"]
        if len(ids) != len(matrix) or len(set(ids)) != len(ids):
            raise ValueError("one vector per unique video required")
    started = time.monotonic()
    labels = HDBSCAN(min_cluster_size=5, metric="euclidean", n_jobs=1).fit_predict(matrix)
    return {
        "rows": len(matrix),
        "dimensions": matrix.shape[1],
        "dtype": str(matrix.dtype),
        "synthetic": synthetic,
        "seconds": time.monotonic() - started,
        "clusters": len(set(labels) - {-1}),
        "noise": int((labels == -1).sum()),
        "resources": resources(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    sample = commands.add_parser("sample")
    sample.add_argument("--manifest", type=Path, required=True)
    sample.add_argument("--report", type=Path, required=True)
    sample.add_argument("--output", type=Path, required=True)
    sample.add_argument("--seed", default="sprint1-2026-12-13")
    sample.add_argument("--size", type=int, default=500, choices=range(1, 501))
    fetch = commands.add_parser("fetch")
    fetch.add_argument("--sample", type=Path, required=True)
    fetch.add_argument("--manifest", type=Path, required=True)
    fetch.add_argument("--report", type=Path, required=True)
    fetch.add_argument("--output", type=Path, required=True)
    fetch.add_argument("--sleep-subtitles", type=float, default=15.0)
    fetch.add_argument("--inter-video-seconds", type=float, default=30.0)
    fetch.add_argument("--live", action="store_true", required=True)
    cluster = commands.add_parser("cluster")
    cluster.add_argument("--matrix", type=Path, required=True)
    cluster.add_argument("--synthetic", action="store_true")
    cluster.add_argument("--output", type=Path, required=True)
    commands.add_parser("resources")
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.command == "sample":
        ids = select_sample(args.manifest, args.report, size=args.size, seed=args.seed)
        args.output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if args.output.exists():
            raise ValueError("sample output already exists")
        save_json(
            args.output,
            {"video_ids": ids, "seed": args.seed, "manifest_sha256": digest(args.manifest)},
        )
        print(json.dumps({"sample_size": len(ids), "sample_sha256": digest(args.output)}))
    elif args.command == "fetch":
        from .core.config import (
            AppSettings,
            CookiesSettings,
            TranscriptionSettings,
        )
        from .ingest.youtube import fetch_cued_transcript

        # Construct explicit non-secret settings without env files or application YAML.
        settings = AppSettings.model_construct(
            cookies=CookiesSettings(file="/nonexistent/measurement-cookies.txt"),
            transcription=TranscriptionSettings(fallback="skip", languages=["ru.*", "en.*"]),
        )
        if not math.isfinite(args.sleep_subtitles) or args.sleep_subtitles < 0:
            parser.error("sleep-subtitles must be finite and nonnegative")
        ids = verify_sample(args.sample, args.manifest, args.report)
        started = time.monotonic()
        result = measure_fetch(
            args.output,
            ids,
            fetcher=lambda url: fetch_cued_transcript(
                url,
                settings,
                sleep_subtitles=args.sleep_subtitles,
                download=partial(
                    isolated_download, diagnostic_directory=args.output / "diagnostics"
                ),
                one_track_at_a_time=True,
            ),
            inter_video_seconds=args.inter_video_seconds,
        )
        result.update(
            {
                "mode": "live_cued_fetch",
                "sample_sha256": digest(args.sample),
                "manifest_sha256": digest(args.manifest),
                "runner": "isolated_no_cookies_no_config",
                "sleep_subtitles": args.sleep_subtitles,
                "inter_video_seconds": args.inter_video_seconds,
                "one_track_at_a_time": True,
                "invocation_seconds": time.monotonic() - started,
                "resources": resources(),
            }
        )
        save_json(args.output / "fetch-summary.json", result)
        print(json.dumps(result))
        return int(result["unattempted"] > 0)
    elif args.command == "cluster":
        result = cluster_file(args.matrix, synthetic=args.synthetic)
        save_json(args.output, result)
        print(json.dumps(result))
    else:
        print(json.dumps(resources()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
