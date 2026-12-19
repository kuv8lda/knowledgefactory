"""The Personal pipeline entry point and its finite SQLite work cycle."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import Field, SecretStr, model_validator

from ..core import paths
from ..core.llm import BatchChat, LlmClient, ManagedChat
from ..core.operations import (
    BudgetBlockedError,
    OperationBlockedError,
    OperationLedger,
    ProviderRejectionError,
    Tariff,
    usd_nanos,
)
from ..core.sqlite_store import SQLiteStore
from ..future.research import advance as advance_research
from ..ingest.queue_worker import collect_queue_sources, fetch_queue_step
from ..ops.backup import audio_directory, create_backup
from ..ops.monitor import collect_alerts, disk_usage, worker_mark, write_health
from .delivery import DeliveryWorker, HttpDeliveryTransport
from .delta import delta_step
from .digest import AttentionProfile, freeze_digest
from .extract import StrictModel, extract_step
from .quick import quick_step
from .semantic import cluster_wave, embed_step
from .waves import freeze_wave

if TYPE_CHECKING:
    from ..core.config import AppSettings

Phase = Literal["quick", "embedding", "extract", "delta", "tts"]


class Price(StrictModel):
    model: str = Field(min_length=1)
    tariff_version: str = Field(min_length=1)
    input_usd: Decimal = Field(ge=0)
    output_usd: Decimal = Field(ge=0)
    units_per_price: int = Field(default=1_000_000, gt=0)

    def as_tariff(self) -> Tariff:
        return Tariff(
            self.tariff_version,
            self.model,
            usd_nanos(self.input_usd),
            usd_nanos(self.output_usd),
            self.units_per_price,
        )


class PersonalPlan(StrictModel):
    timezone: str = "UTC"
    collect: bool = False
    prices: dict[Phase, Price] = Field(default_factory=dict)
    archive_budget_usd: Decimal | None = Field(default=None, ge=0)
    monthly_budget_usd: Decimal | None = Field(default=None, ge=0)
    daily_reserve_usd: Decimal = Field(default=Decimal(0), ge=0)
    embedding_dimensions: int = Field(default=1536, ge=1, le=8192)
    minimum_cluster_size: int = Field(default=5, ge=2, le=100)
    fragment_transport: Literal["sync", "batch"] = "sync"
    processing_budget: Literal["archive", "monthly"] = "archive"
    wave_size: int = Field(default=5000, ge=1, le=5000)
    wave_seed: str = "personal-v1"
    steps_per_pass: int = Field(default=50, ge=1, le=5000)
    poll_seconds: float = Field(default=30, gt=0)
    delivery: bool = False
    backup: bool = False
    tts_voice: str = ""
    tts_speed: float | None = Field(default=None, ge=0.25, le=4, allow_inf_nan=False)
    telegraph_token: SecretStr = SecretStr("")

    @model_validator(mode="after")
    def explicit_budgets(self) -> PersonalPlan:
        # Persisted allocations track prior spending. They are not permission for a new plan.
        limit = (
            self.archive_budget_usd
            if self.processing_budget == "archive"
            else self.monthly_budget_usd
        )
        if self.prices.keys() - {"tts"} and limit is None:
            raise ValueError("processing requires its explicit budget")
        if self.delivery and self.monthly_budget_usd is None:
            raise ValueError("delivery requires an explicit monthly budget")
        if self.daily_reserve_usd > (self.monthly_budget_usd or 0):
            raise ValueError("daily reserve exceeds monthly budget")
        return self


def load_plan(path: Path) -> PersonalPlan:
    if not path.is_file():
        return PersonalPlan()
    try:
        return PersonalPlan.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("the Personal configuration is invalid") from None


def _profile(path: Path) -> AttentionProfile | None:
    if not path.is_file():
        return None
    try:
        return AttentionProfile.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


@contextmanager
def exclusive_worker(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OperationBlockedError("the Knowledge Factory worker is already running") from None
        yield


def _configure(ledger: OperationLedger, plan: PersonalPlan, now: datetime) -> None:
    if plan.archive_budget_usd is not None:
        ledger.configure("archive", usd_nanos(plan.archive_budget_usd))
    if plan.monthly_budget_usd is not None:
        ledger.configure(
            now.astimezone(UTC).strftime("%Y-%m"),
            usd_nanos(plan.monthly_budget_usd),
            protected_nanos=usd_nanos(plan.daily_reserve_usd),
        )


def _scan(queue: SQLiteStore, settings: AppSettings, day: str, window: int) -> None:
    now = time.time()
    with queue.connection:
        queue.connection.execute("BEGIN IMMEDIATE")
        previous = queue.connection.execute(
            "SELECT attempts,completed,retry_at FROM worker_scans WHERE local_date=?", (day,)
        ).fetchone()
        if previous is not None and (previous[0] >= 3 or previous[1] or previous[2] > now):
            return
        queue.connection.execute(
            "INSERT INTO worker_scans VALUES (?,1,0,?) ON CONFLICT(local_date) DO UPDATE SET "
            "attempts=worker_scans.attempts+1,retry_at=excluded.retry_at",
            (day, now + 600),
        )
    healthy = False
    with suppress(OSError, RuntimeError, ValueError):
        healthy = collect_queue_sources(settings, queue, window)
    with queue.connection:
        queue.connection.execute(
            "UPDATE worker_scans SET completed=? WHERE local_date=?", (healthy, day)
        )


def _embed_and_cluster(
    queue: SQLiteStore,
    ledger: OperationLedger,
    client: LlmClient,
    plan: PersonalPlan,
    prices: dict[Phase, Tariff],
    day: str,
    limit: int,
) -> list[str]:
    if "embedding" not in prices:
        return []
    price = prices["embedding"]
    waves = [row[0] for row in queue.connection.execute("SELECT wave_id FROM waves ORDER BY rowid")]
    pending = queue.connection.execute(
        "SELECT 1 FROM queue q WHERE q.status='quick_done' AND q.payload_json ->> '$.quick.text_sha256' IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM wave_candidates w WHERE w.selected=1 "
        "AND w.text_sha256=q.payload_json ->> '$.quick.text_sha256') LIMIT 1"
    ).fetchone()
    if pending:
        wave = freeze_wave(
            queue, f"{day}-{len(waves) + 1}", seed=plan.wave_seed, size=plan.wave_size
        )
        waves.append(wave.wave_id)
    todo = queue.connection.execute(
        "SELECT DISTINCT q.video_id FROM wave_candidates w JOIN queue q USING(video_id) "
        "WHERE w.selected=1 AND q.status='quick_done' AND q.next_attempt_at<=? ORDER BY q.rowid LIMIT ?",
        (time.time(), limit),
    ).fetchall()
    for row in todo:
        claim = queue.claim("personal-embedding", status="quick_done", video_id=row[0])
        if claim is not None:
            embed_step(
                queue,
                ledger,
                client,
                claim,
                price,
                plan.embedding_dimensions,
                archive=plan.processing_budget == "archive",
            )
    runs = []
    for wave_id in waves:
        with suppress(OperationBlockedError):
            runs.append(
                cluster_wave(
                    queue,
                    wave_id,
                    price.model,
                    plan.embedding_dimensions,
                    min_size=plan.minimum_cluster_size,
                )
            )
    return runs


def _extract_members(
    queue: SQLiteStore,
    ledger: OperationLedger,
    client: ManagedChat,
    prices: dict[Phase, Tariff],
    runs: list[str],
    limit: int,
    *,
    archive: bool,
) -> None:
    remaining = limit
    for run_id in runs:
        while remaining:
            row = queue.connection.execute(
                "SELECT c.video_id,c.representative_id FROM cluster_members c JOIN queue q "
                "ON q.video_id=c.video_id JOIN queue r ON r.video_id=c.representative_id "
                "WHERE c.run_id=? AND q.status='fetched_full' AND q.next_attempt_at<=? "
                "AND ((c.video_id=c.representative_id AND ?) OR "
                "(c.video_id!=c.representative_id AND ? AND r.status IN ('extracted','done'))) "
                "ORDER BY (c.video_id=c.representative_id) DESC,q.rowid LIMIT 1",
                (run_id, time.time(), "extract" in prices, "delta" in prices),
            ).fetchone()
            if row is None:
                break
            claim = queue.claim("personal-extract", status="fetched_full", video_id=row[0])
            if claim is None:
                break
            remaining -= 1
            if row[0] == row[1]:
                extract_step(queue, ledger, client, claim, prices["extract"], archive=archive)
            else:
                delta_step(queue, ledger, client, claim, prices["delta"], run_id, archive=archive)


def run_cycle(
    queue: SQLiteStore,
    settings: AppSettings,
    plan: PersonalPlan,
    *,
    client: LlmClient | None,
    delivery: DeliveryWorker | None,
    profile: AttentionProfile | None,
    limit: int,
    now: datetime,
) -> dict[str, object]:
    if limit < 1:
        raise ValueError("cycle limit must be positive")
    if queue.connection.execute("SELECT 1 FROM restore_fence LIMIT 1").fetchone():
        # Stop even unpriced collection and budget changes until the lost interval is closed.
        return {"issue": {"status": "restore_fenced"}, "delivery": "blocked"}
    day = now.astimezone(ZoneInfo(plan.timezone)).date().isoformat()
    prices = {phase: price.as_tariff() for phase, price in plan.prices.items()}
    ledger = OperationLedger(queue)
    _configure(ledger, plan, now)
    before = queue.status_summary()["by_status"]
    if plan.collect:
        _scan(queue, settings, day, settings.processing.scan_window)
        for _ in range(limit):
            claim = queue.claim("personal-fetch", status="pending")
            if claim is None:
                break
            fetch_queue_step(settings, queue, claim)
    if client is not None:
        if "quick" in prices:
            for _ in range(limit):
                claim = queue.claim("personal-quick", status="fetched")
                if claim is None:
                    break
                quick_step(
                    queue,
                    ledger,
                    client,
                    claim,
                    prices["quick"],
                    settings.annotation,
                    archive=plan.processing_budget == "archive",
                )
        runs = _embed_and_cluster(queue, ledger, client, plan, prices, day, limit)
        if runs and plan.fragment_transport == "batch":
            batch_worker = client.batch_worker(queue)
            with batch_worker.transport:
                _extract_members(
                    queue,
                    ledger,
                    BatchChat(batch_worker),
                    prices,
                    runs,
                    limit,
                    archive=plan.processing_budget == "archive",
                )
        else:
            _extract_members(
                queue,
                ledger,
                client,
                prices,
                runs,
                limit,
                archive=plan.processing_budget == "archive",
            )
    outcome = freeze_digest(queue, profile, plan.timezone, now=now)
    delivery_state = "disabled"
    if outcome.issue_id is not None and delivery is not None and "tts" in prices:
        try:
            delivery_state = delivery.step(
                outcome.issue_id,
                settings.telegram_channel_id or settings.telegram.channel_id,
                plan.tts_voice,
                prices["tts"],
            )
        except (BudgetBlockedError, OperationBlockedError, ProviderRejectionError):
            delivery_state = "blocked"
    worker_mark(
        queue,
        progressed=before != queue.status_summary()["by_status"]
        or delivery_state in ("audio", "page"),
    )
    return {"issue": asdict(outcome), "delivery": delivery_state}


def run_personal(
    settings: AppSettings, *, service: bool, limit: int | None, plan_path: Path | None
) -> int:
    if limit is not None and limit < 1:
        raise ValueError("Personal run limit must be positive")
    state = paths.state_dir()
    with (
        exclusive_worker(state / "factory.lock"),
        httpx.Client(timeout=60) as http,
        ExitStack() as stack,
    ):
        selected = plan_path or paths.config_local_dir() / "personal.json"
        plan = load_plan(selected)
        profile_path = paths.config_local_dir() / "attention.json"
        client = LlmClient(settings) if plan.prices and settings.openrouter_api_key else None
        if client is not None:
            stack.callback(client.client.close)
        now = datetime.now(UTC)
        while True:
            if disk_usage(state) < 0.95:
                with SQLiteStore(state / "queue.sqlite3") as queue:
                    target = settings.telegram_channel_id or settings.telegram.channel_id
                    tg_key = settings.telegram_bot_token or settings.telegram.bot_token
                    page_key = plan.telegraph_token.get_secret_value()
                    wire = (
                        HttpDeliveryTransport(
                            http,
                            speech_key=settings.openrouter_api_key,
                            telegraph_token=page_key,
                            telegram_token=tg_key,
                            speech_speed=plan.tts_speed,
                        )
                        if plan.delivery
                        and target
                        and tg_key
                        and page_key
                        and settings.openrouter_api_key
                        else None
                    )
                    delivery = (
                        DeliveryWorker(
                            queue, wire, audio_directory(state), speech_speed=plan.tts_speed
                        )
                        if wire
                        else None
                    )
                    try:
                        advance_research(paths.config_local_dir() / "research.sqlite3")
                    except (OSError, sqlite3.Error, ValueError):
                        print("Local research step unavailable", flush=True)
                    result = run_cycle(
                        queue,
                        settings,
                        plan,
                        client=client,
                        delivery=delivery,
                        profile=_profile(profile_path),
                        limit=limit if limit is not None else plan.steps_per_pass,
                        now=now,
                    )
                    print(json.dumps(result, sort_keys=True), flush=True)
                if plan.backup:
                    root = paths.project_root() / "backups"
                    root.mkdir(mode=0o700, exist_ok=True)
                    snapshot = root / now.date().isoformat()
                    if not snapshot.exists():
                        create_backup(state / "queue.sqlite3", snapshot)
            if event_dir := os.environ.get("KF_EVENT_DIR"):
                try:
                    write_health(Path(event_dir), collect_alerts(state / "queue.sqlite3", state))
                except OSError:
                    print("Worker health projection unavailable", flush=True)
            if not service:
                return 0
            time.sleep(plan.poll_seconds)
            now = datetime.now(UTC)
