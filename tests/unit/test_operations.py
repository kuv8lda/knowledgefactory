"""Exercise the durable budget with local transports and deterministic clocks."""

import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from unittest.mock import Mock

import httpx
import pytest
from openai import APITimeoutError

from knowledge_factory.core.config import AppSettings
from knowledge_factory.core.llm import LlmClient
from knowledge_factory.core.operations import (
    BudgetBlockedError,
    OperationBlockedError,
    OperationLedger,
    OperationRequest,
    ProviderRejectionError,
    Receipt,
    Tariff,
    request_fingerprint,
)
from knowledge_factory.core.sqlite_store import SQLiteStore

JAN = datetime(2026, 1, 31, 23, 59, tzinfo=UTC).timestamp()
FEB = JAN + 60


def request(key: str, amount: int, *, archive: bool = False, priority: bool = False):
    return OperationRequest(
        key,
        "quick",
        key,
        Tariff("price-1", "fixture", amount, 0, 1),
        1,
        0,
        archive=archive,
        priority=priority,
    )


def test_exact_budget_protects_daily_work_and_archive_is_separate(tmp_path):
    with SQLiteStore(tmp_path / "queue.sqlite3") as store:
        ledger = OperationLedger(store)
        ledger.configure("archive", 10)
        ledger.configure("2026-01", 100, protected_nanos=30)
        ledger.prepare(request("ordinary", 70), now=JAN)
        with pytest.raises(BudgetBlockedError):
            ledger.prepare(request("too_much", 1), now=JAN)
        ledger.prepare(request("release", 30, priority=True), now=JAN)
        ledger.prepare(request("archive", 10, archive=True), now=JAN)
        assert ledger.totals("2026-01") == {"spent": 0, "reserved": 100, "ordinary": 70}
        assert ledger.totals("archive")["reserved"] == 10
        with pytest.raises(OperationBlockedError):
            ledger.prepare(request("ordinary", 69), now=JAN)


def test_unknown_survives_restart_rollover_and_late_receipt(tmp_path):
    path = tmp_path / "queue.sqlite3"
    with SQLiteStore(path) as store:
        ledger = OperationLedger(store)
        ledger.configure("2026-01", 100)
        send = Mock(side_effect=TimeoutError("SYNTHETIC_SECRET_MARKER"))
        planned = request("video:v1:quick:0", 80)
        with pytest.raises(OperationBlockedError, match="submission result is unknown") as error:
            ledger.execute(planned, send, clock=lambda: JAN)
        send.assert_called_once()
        assert "SYNTHETIC_SECRET_MARKER" not in str(error.value)
    with SQLiteStore(path) as store:
        ledger = OperationLedger(store)
        ledger.configure("2026-02", 100)
        with pytest.raises(OperationBlockedError):
            ledger.execute(planned, send, clock=lambda: FEB)
        assert ledger.totals("2026-01")["reserved"] == 80
        assert ledger.totals("2026-02")["reserved"] == 0
        receipt = Receipt("provider:id", 50, {"ok": True})
        ledger.settle(planned.key, receipt, now=FEB)
        ledger.settle(planned.key, receipt, now=FEB)
        assert ledger.execute(planned, send, clock=lambda: FEB) == receipt
        send.assert_called_once()
        assert ledger.totals("2026-01") == {"spent": 50, "reserved": 0, "ordinary": 50}
        ledger.prepare(request("other", 50), now=FEB)
        ledger.claim_send("other", now=FEB)
        with pytest.raises(OperationBlockedError, match="already assigned"):
            ledger.settle("other", receipt, now=FEB)
        assert ledger.totals("2026-02")["reserved"] == 50


def test_provider_excess_is_recorded_and_blocks_future_paid_work(tmp_path):
    with SQLiteStore(tmp_path / "queue.sqlite3") as store:
        ledger = OperationLedger(store)
        ledger.configure("2026-01", 100)
        ledger.execute(
            request("first", 10), lambda: Receipt("provider:a", 12, {}), clock=lambda: JAN
        )
        assert ledger.totals("2026-01")["spent"] == 12
        with pytest.raises(BudgetBlockedError, match="provider cost exceeded"):
            ledger.prepare(request("next", 10), now=JAN)


def test_retry_after_is_persistent_and_attempts_are_bounded(tmp_path):
    with SQLiteStore(tmp_path / "queue.sqlite3") as store:
        ledger = OperationLedger(store)
        ledger.configure("2026-01", 100)
        planned = request("rate-limited", 70)
        send = Mock(side_effect=ProviderRejectionError(429, 5))
        with pytest.raises(ProviderRejectionError):
            ledger.execute(planned, send, clock=lambda: JAN)
        with pytest.raises(OperationBlockedError):
            ledger.execute(planned, send, clock=lambda: JAN + 4)
        for offset in (5, 10):
            with pytest.raises(ProviderRejectionError):
                ledger.execute(planned, send, clock=lambda offset=offset: JAN + offset)
        with pytest.raises(OperationBlockedError):
            ledger.execute(planned, send, clock=lambda: JAN + 20)
        assert send.call_count == 3
        assert ledger.totals("2026-01")["reserved"] == 0


@pytest.mark.parametrize("code", [400, 401, 403, 404, 429])
def test_permanent_or_long_provider_rejection_releases_reserve(tmp_path, code):
    with SQLiteStore(tmp_path / "queue.sqlite3") as store:
        ledger = OperationLedger(store)
        ledger.configure("2026-01", 20)
        planned = request("refused", 20)
        send = Mock(side_effect=ProviderRejectionError(code, retry_after=600.01))
        with pytest.raises(ProviderRejectionError):
            ledger.execute(planned, send, clock=lambda: JAN)
        with pytest.raises(OperationBlockedError):
            ledger.execute(planned, send, clock=lambda: JAN)
        send.assert_called_once()
        assert ledger.totals("2026-01")["reserved"] == 0


def test_concurrent_reservations_cannot_overspend(tmp_path):
    path = tmp_path / "queue.sqlite3"
    with SQLiteStore(path) as store:
        OperationLedger(store).configure("2026-01", 100)
    barrier = Barrier(2)

    def reserve(key):
        with SQLiteStore(path) as store:
            barrier.wait(timeout=5)
            try:
                OperationLedger(store).prepare(request(key, 60), now=JAN)
            except BudgetBlockedError:
                return False
        return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(reserve, ["one", "two"])) == [False, True]


def test_managed_chat_never_retries_sdk_timeout_or_uses_fallback(tmp_path, monkeypatch):
    settings = AppSettings(OPENROUTER_API_KEY="synthetic", llm={"fallback_models": ["fallback"]})
    client = LlmClient(settings)
    client._throttle = lambda: None
    invocation = Mock(side_effect=APITimeoutError(httpx.Request("POST", "https://example.invalid")))
    option = Mock()
    option.return_value.chat.completions.create = invocation
    monkeypatch.setattr(client.client, "with_options", option)
    params = {
        "model": "fixture",
        "messages": [{"role": "user", "content": "fixture"}],
        "max_tokens": 30,
    }
    planned = OperationRequest(
        "unique",
        "extract",
        request_fingerprint(["chat", params]),
        Tariff("v1", "fixture", 10, 10, 1),
        1000,
        30,
        archive=True,
    )
    with SQLiteStore(tmp_path / "queue.sqlite3") as store:
        ledger = OperationLedger(store)
        ledger.configure("archive", 20000)
        for _ in range(2):
            with pytest.raises(OperationBlockedError):
                client.managed_chat(ledger, planned, params)
        assert ledger.totals("archive")["reserved"] == 10300
    option.assert_called_once_with(max_retries=0)
    invocation.assert_called_once_with(**params)


def test_sigkill_after_send_requires_reconciliation(tmp_path):
    path = tmp_path / "queue.sqlite3"
    synthetic_post = tmp_path / "posts"
    script = """
import os
import signal
import sys
from pathlib import Path
from knowledge_factory.core.operations import OperationLedger, OperationRequest, Tariff
from knowledge_factory.core.sqlite_store import SQLiteStore

def send():
    Path(sys.argv[2]).write_text('one fake POST')
    os.kill(os.getpid(), signal.SIGKILL)

with SQLiteStore(Path(sys.argv[1])) as db:
    ledger = OperationLedger(db)
    ledger.configure('archive', 100)
    ledger.execute(
        OperationRequest('killed', 'quick', 'killed', Tariff('price-1', 'fixture', 70, 0, 1),
                         1, 0, archive=True),
        send,
    )
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(path), str(synthetic_post)], check=False, timeout=15
    )
    assert result.returncode == -signal.SIGKILL
    assert synthetic_post.read_text() == "one fake POST"
    with SQLiteStore(path) as store:
        ledger = OperationLedger(store)
        retry = Mock()
        with pytest.raises(OperationBlockedError):
            ledger.execute(request("killed", 70, archive=True), retry)
        retry.assert_not_called()
        assert ledger.totals("archive")["reserved"] == 70
        ledger.settle("killed", Receipt("provider:reconciled", 60, {}))
        assert ledger.totals("archive") == {"spent": 60, "reserved": 0, "ordinary": 60}


def test_known_result_with_unconfirmed_invoice_holds_full_reserve(tmp_path):
    with SQLiteStore(tmp_path / "queue.sqlite3") as store:
        ledger = OperationLedger(store)
        ledger.configure("archive", 100)
        planned = request("fee-only", 70, archive=True)
        provisional = Receipt("provider:fee-only", None, {"ok": True})
        send = Mock(return_value=provisional)
        assert ledger.execute(planned, send, clock=lambda: JAN) == provisional
        assert ledger.execute(planned, send, clock=lambda: JAN) == provisional
        send.assert_called_once()
        assert ledger.totals("archive")["reserved"] == 70
        ledger.settle(planned.key, Receipt(provisional.id, 50, provisional.result))
        assert ledger.totals("archive") == {"spent": 50, "reserved": 0, "ordinary": 50}


def test_speech_bills_are_unique_and_an_overrun_halts_the_next_operation(tmp_path):
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        ledger = OperationLedger(db)
        ledger.configure("2026-01", 100)
        for key in ("first", "second"):
            plan = OperationRequest(key, "tts", key, Tariff("v1", "fixture", 1, 0, 1), 10, 0)
            ledger.prepare(plan, now=JAN)
            ledger.claim_send(key, now=JAN)
            ledger.settle(key, Receipt(f"tts-artifact:{key}", None, {"invalid": True}))
        ledger.reconcile_speech("first", "first", "gen-a", 5)
        with pytest.raises(OperationBlockedError):
            ledger.reconcile_speech("second", "second", "gen-a", 5)
        assert ledger.totals("2026-01")["reserved"] == 10
        ledger.reconcile_speech("second", "second", "gen-b", 12)
        assert not ledger.charge_confirmed("second")
        assert ledger.totals("2026-01")["spent"] == 17
        with pytest.raises(BudgetBlockedError, match="exceeded"):
            ledger.prepare(request("third", 1), now=JAN)
