"""Collect resumable flat YouTube manifests without loading application secrets.

Run with ``python -m knowledge_factory.ingest.manifest --sources ... --output ...``.
The original channel URLs are retained: explicit /videos excludes Shorts/live tabs;
a channel root lets yt-dlp enumerate its supported upload tabs.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

_FORMAT_VERSION = 1
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")


def _validate_channels(values: Any) -> list[str]:
    if not isinstance(values, list) or not values:
        raise ValueError("sources must contain a nonempty youtube_channels list")
    channels: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise ValueError("source channel must be a YouTube URL")
        channel = value.strip()
        parsed = urlsplit(channel)
        if (
            parsed.scheme != "https"
            or parsed.netloc not in ("youtube.com", "www.youtube.com")
            or not parsed.path.startswith(("/@", "/channel/", "/c/", "/user/"))
            or parsed.query
            or parsed.fragment
            or any(char.isspace() for char in channel)
        ):
            raise ValueError("source channel must be an HTTPS YouTube channel URL")
        if channel not in channels:
            channels.append(channel)
    return channels


def load_channels(path: Path) -> list[str]:
    """Read only the explicitly supplied non-secret source manifest."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("sources must be a YAML object")
    return _validate_channels(data.get("youtube_channels"))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _publish(path: Path, temporary: Path) -> None:
    os.replace(temporary, path)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _save_json(path: Path, value: Any) -> None:
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        _publish(path, temporary)
    finally:
        temporary.unlink(missing_ok=True)


def _normalized_row(raw: str, channel: str) -> dict[str, Any] | None:
    try:
        item = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(item, dict) or not isinstance(item.get("id"), str):
        return None
    if not _VIDEO_ID.fullmatch(item["id"]):
        return None
    date = item.get("upload_date")
    if isinstance(date, str) and re.fullmatch(r"\d{8}", date):
        try:
            datetime.strptime(date, "%Y%m%d")
        except ValueError:
            date = None
    else:
        date = None
    return {
        "video_id": item["id"],
        "channel": channel,
        "title": item.get("title") if isinstance(item.get("title"), str) else None,
        "upload_date": date,
    }


def collect_channel(
    channel: str,
    output: Path,
    *,
    timeout: int,
    lock_fd: int | None = None,
    window_size: int | None = None,
) -> dict[str, Any]:
    """Spool one subprocess to disk; never accumulate a channel's stdout in RAM."""
    key = hashlib.sha256(channel.encode()).hexdigest()
    artifact = output / f"{key}.jsonl"
    pending = output / f".{key}.pending"
    errors = output / f"{key}.stderr.log"
    command = [
        sys.executable,
        "-I",
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--no-plugin-dirs",
        "--no-cache-dir",
        "--flat-playlist",
        "--lazy-playlist",
        "--dump-json",
        "--skip-download",
        "--no-progress",
        "--sleep-requests",
        "2",
        "--socket-timeout",
        "30",
        "--retries",
        "3",
        "--extractor-retries",
        "3",
        "--",
        channel,
    ]
    if window_size is not None:
        if window_size <= 0:
            raise ValueError("window_size must be positive")
        command[-2:-2] = ["--playlist-end", str(window_size)]
    timed_out = False
    error: str | None = None
    with (
        pending.open("w", encoding="utf-8") as stdout,
        errors.open("w", encoding="utf-8") as stderr,
    ):
        try:
            result = subprocess.run(
                command,
                stdout=stdout,
                stderr=stderr,
                timeout=timeout,
                env={"PATH": os.defpath, "HOME": "/nonexistent", "LANG": "C.UTF-8"},
                text=True,
                check=False,
                # Keep the run locked even if the collector dies before this child.
                pass_fds=() if lock_fd is None else (lock_fd,),
            )
            exit_code = result.returncode
        except subprocess.TimeoutExpired:
            timed_out, exit_code, error = True, 124, "timeout"
        except OSError as exc:
            exit_code, error = 127, type(exc).__name__
        stdout.flush()
        os.fsync(stdout.fileno())
    _publish(artifact, pending)
    valid = invalid = 0
    with artifact.open(encoding="utf-8") as stream:
        for raw in stream:
            if not raw.strip():
                continue
            if _normalized_row(raw, channel) is None:
                invalid += 1
            else:
                valid += 1
    status = "ok" if exit_code == 0 and invalid == 0 else "partial" if valid else "error"
    return {
        "channel": channel,
        "status": status,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "error": error,
        "valid_rows": valid,
        "invalid_rows": invalid,
        "artifact": artifact.name,
        "sha256": _sha256(artifact),
        "stderr": errors.name,
    }


@dataclass(frozen=True)
class ScanResult:
    """Consume video_ids inside the scan context; it streams a local artifact."""

    video_ids: Iterator[str]
    is_complete: bool
    window_size: int | None
    error: str | None


def channel_fingerprint(channel: str) -> str:
    """Bind a watermark to one source and this scanner contract, not its window."""
    return hashlib.sha256(
        json.dumps([_FORMAT_VERSION, "inventory-v1", channel]).encode()
    ).hexdigest()


def _inventory_ids(artifact: Path, channel: str) -> Generator[str, None, None]:
    with artifact.open(encoding="utf-8") as stream:
        for raw in stream:
            item = _normalized_row(raw, channel)
            if item is not None:
                yield item["video_id"]


@contextmanager
def scan_channel_inventory(
    channel: str,
    output: Path,
    *,
    window_size: int | None = None,
    timeout: int = 1800,
) -> Iterator[ScanResult]:
    """Collect a fresh inventory under a lock, never reuse manifest checkpoints.

    The child inherits the lock even if its parent dies. Temporary artifacts are
    private to this scan and removed on normal exit; no inventory stays in RAM.
    """
    channel = _validate_channels([channel])[0]
    if window_size is not None and window_size <= 0:
        raise ValueError("window_size must be positive")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another manifest collector is running") from exc
        with tempfile.TemporaryDirectory(prefix="scan-", dir=output) as directory:
            local = Path(directory)
            result = collect_channel(
                channel, local, timeout=timeout, lock_fd=lock.fileno(), window_size=window_size
            )
            error = result["error"]
            if error is None and result["exit_code"] != 0:
                error = f"exit_code={result['exit_code']}"
            if error is None and result["invalid_rows"]:
                error = f"invalid_rows={result['invalid_rows']}"
            ids = _inventory_ids(local / result["artifact"], channel)
            try:
                yield ScanResult(
                    ids, result["status"] == "ok" and window_size is None, window_size, error
                )
            finally:
                ids.close()


def _build_locked(channels: list[str], output: Path, timeout: int, lock_fd: int) -> dict[str, Any]:
    fingerprint = hashlib.sha256(json.dumps([_FORMAT_VERSION, channels]).encode()).hexdigest()
    checkpoint = output / "checkpoint.json"
    if checkpoint.exists():
        state = json.loads(checkpoint.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or state.get("fingerprint") != fingerprint:
            raise ValueError("source fingerprint differs; use a new output directory")
    else:
        state = {"fingerprint": fingerprint, "channels": {}}
        _save_json(checkpoint, state)
    results: list[dict[str, Any]] = []
    for index, channel in enumerate(channels, 1):
        print(f"Channel {index}/{len(channels)}", flush=True)
        existing = state["channels"].get(channel)
        key = hashlib.sha256(channel.encode()).hexdigest()
        artifact = output / f"{key}.jsonl"
        if (
            existing
            and existing.get("status") == "ok"
            and artifact.is_file()
            and existing.get("sha256") == _sha256(artifact)
        ):
            result = existing
        else:
            result = collect_channel(channel, output, timeout=timeout, lock_fd=lock_fd)
            state["channels"][channel] = result
            _save_json(checkpoint, state)
        results.append(result)
        print(f"  {result['status']}: {result['valid_rows']} rows", flush=True)
    seen: set[str] = set()
    duplicates = missing_dates = 0
    descriptor, name = tempfile.mkstemp(dir=output, prefix=".manifest.")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as target:
            for result in results:
                with (output / result["artifact"]).open(encoding="utf-8") as source:
                    for raw in source:
                        item = _normalized_row(raw, result["channel"])
                        if item is None:
                            continue
                        if item["video_id"] in seen:
                            duplicates += 1
                            continue
                        seen.add(item["video_id"])
                        missing_dates += item["upload_date"] is None
                        target.write(json.dumps(item, ensure_ascii=False) + "\n")
            target.flush()
            os.fsync(target.fileno())
        _publish(output / "manifest.jsonl", temporary)
    finally:
        temporary.unlink(missing_ok=True)
    report = {
        "format_version": _FORMAT_VERSION,
        "fingerprint": fingerprint,
        "generated_at": datetime.now(UTC).isoformat(),
        "complete": all(item["status"] == "ok" for item in results),
        "unique_videos": len(seen),
        "duplicate_videos": duplicates,
        "missing_upload_date": missing_dates,
        "channels": results,
        "manifest_sha256": _sha256(output / "manifest.jsonl"),
        "paid_api_cost_usd": 0,
    }
    _save_json(output / "report.json", report)
    return report


def build_manifest(channels: list[str], output: Path, *, timeout: int = 1800) -> dict[str, Any]:
    """Resume successful channels; retry incomplete ones under a single-run lock."""
    channels = _validate_channels(channels)
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another manifest collector is running") from exc
        return _build_locked(channels, output, timeout, lock.fileno())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args(argv)
    try:
        report = build_manifest(load_channels(args.sources), args.output, timeout=args.timeout)
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as exc:
        print(f"Manifest failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                key: report[key]
                for key in (
                    "complete",
                    "unique_videos",
                    "duplicate_videos",
                    "missing_upload_date",
                    "paid_api_cost_usd",
                )
            }
        )
    )
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
