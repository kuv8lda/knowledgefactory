"""Read-only worker observations and durable notification deduplication."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from ..core.sqlite_store import SQLiteStore

_EVENT = re.compile(r"(worker_oom|worker_failed):[0-9a-f]{64}")
_HEALTH = frozenset(
    {
        "disk_above_80_percent",
        "worker_progress_stalled",
        "queue_retry_limit",
        "provider_authentication_failed",
        "provider_result_unknown",
        "allocated_budget_exhausted",
        "restored_data_requires_reconciliation",
        "queue_unavailable",
        "worker_child_killed",
    }
)


def _publish(directory: Path, name: str, data: str) -> None:
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(data.encode("ascii"))
            handle.flush()
            # This directory contains only whitelisted categories and opaque event keys.
            os.fchmod(handle.fileno(), 0o644)
            os.fsync(handle.fileno())
            os.replace(temp, directory / name)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temp.unlink(missing_ok=True)


def record_exit(directory: Path, result: str, invocation: str) -> None:
    """ExecStopPost runs before the next start, including after a worker SIGKILL."""
    if result == "success":
        return
    if not result or not re.fullmatch("[0-9a-f]{32}", invocation):
        raise ValueError("systemd service result and invocation ID required")
    category = "worker_oom" if result == "oom-kill" else "worker_failed"
    key = hashlib.sha256(invocation.encode("ascii")).hexdigest()
    _publish(directory, f"{category}:{key}", "")


def write_health(directory: Path, events: tuple[str, ...]) -> None:
    _publish(directory, "health", "\n".join(sorted(_HEALTH.intersection(events))))


def projected_alerts(
    directory: Path, result: str | None, *, now: float | None = None
) -> tuple[str, ...]:
    """The isolated bot reads no application DB, service environment or journal."""
    alerts: set[str] = set()
    if result == "start-limit-hit":
        alerts.add("worker_crash_loop")
    try:
        alerts.update(p.name for p in directory.iterdir() if _EVENT.fullmatch(p.name))
        health = directory / "health"
        if health.is_symlink() or not health.is_file() or health.stat().st_size > 1024:
            raise ValueError("missing worker health projection")
        alerts.update(_HEALTH.intersection(health.read_text(encoding="ascii").splitlines()))
        if (time.time() if now is None else now) - health.stat().st_mtime > 86_400:
            alerts.add("worker_progress_stalled")
    except (OSError, ValueError):
        alerts.add("queue_unavailable")
    return tuple(sorted(alerts))


def worker_mark(queue: SQLiteStore, *, progressed: bool) -> None:
    with queue.connection:
        now = time.time()
        queue.connection.execute(
            "INSERT INTO worker_heartbeat VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET "
            "last_seen=excluded.last_seen, last_progress=CASE WHEN ? THEN excluded.last_progress "
            "ELSE worker_heartbeat.last_progress END",
            (now, now, progressed),
        )


def disk_usage(path: Path) -> float:
    health = shutil.disk_usage(path)
    return health.used / health.total


def collect_alerts(
    queue_path: Path,
    data: Path,
    *,
    service_result: str | None = None,
    now: float | None = None,
    max_idle: float = 86_400,
    usage: Callable[[Path], float] = disk_usage,
) -> tuple[str, ...]:
    now = time.time() if now is None else now
    alerts = set()
    if usage(data) > 0.80:
        alerts.add("disk_above_80_percent")
    if service_result == "start-limit-hit":
        alerts.add("worker_crash_loop")
    elif service_result == "oom-kill":
        alerts.add("worker_oom")
    elif service_result in ("exit-code", "signal", "timeout"):
        alerts.add("worker_failed")
    try:
        with SQLiteStore(queue_path, read_only=True) as db:
            conn = db.connection
            beat = conn.execute(
                "SELECT last_seen,last_progress FROM worker_heartbeat WHERE id=1"
            ).fetchone()
            if beat is None or now - beat[0] > max_idle or now - beat[1] > max_idle:
                alerts.add("worker_progress_stalled")
            if conn.execute(
                "SELECT 1 FROM queue WHERE last_error='child_killed' LIMIT 1"
            ).fetchone():
                alerts.add("worker_child_killed")
            if conn.execute("SELECT 1 FROM queue WHERE retries>=3 LIMIT 1").fetchone():
                alerts.add("queue_retry_limit")
            if conn.execute(
                "SELECT 1 FROM queue WHERE last_error='auth_failed' UNION ALL "
                "SELECT 1 FROM operations WHERE rejection_code IN (401,403) LIMIT 1"
            ).fetchone():
                alerts.add("provider_authentication_failed")
            if conn.execute("SELECT 1 FROM operations WHERE state='unknown' LIMIT 1").fetchone():
                alerts.add("provider_result_unknown")
            if conn.execute(
                "SELECT 1 FROM budget_limits b JOIN operations o ON o.period=b.period "
                "WHERE o.state!='rejected' GROUP BY b.period,b.limit_nanos "
                "HAVING sum(coalesce(o.actual_nanos,o.reserve_nanos)) >= b.limit_nanos"
            ).fetchone():
                alerts.add("allocated_budget_exhausted")
            if conn.execute("SELECT 1 FROM restore_fence LIMIT 1").fetchone():
                alerts.add("restored_data_requires_reconciliation")
    except (sqlite3.Error, ValueError, OSError):
        alerts.add("queue_unavailable")
    return tuple(sorted(alerts))


def notify_once(
    state_file: Path,
    events: tuple[str, ...],
    send: Callable[[str], None],
    *,
    now: float | None = None,
    quiet_seconds: int = 86_400,
) -> int:
    """Keep the attempt before sending so an uncertain notification cannot cause a storm."""
    now = time.time() if now is None else now
    sent = 0
    state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    state_file.touch(mode=0o600, exist_ok=True)
    connection = sqlite3.connect(state_file)
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS suppression (event TEXT PRIMARY KEY, attempt_at REAL)"
        )
        for event in events:
            incident = _EVENT.fullmatch(event)
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                previous = connection.execute(
                    "SELECT attempt_at FROM suppression WHERE event=?", (event,)
                ).fetchone()
                if previous is not None and (incident or now - previous[0] < quiet_seconds):
                    continue
                connection.execute(
                    "INSERT INTO suppression VALUES (?,?) ON CONFLICT(event) DO UPDATE SET attempt_at=excluded.attempt_at",
                    (event, now),
                )
            try:
                send(incident[1] if incident else event)
            except Exception:
                # The durable attempt remains recorded even on timeout.
                continue
            sent += 1
    finally:
        connection.close()
    return sent
