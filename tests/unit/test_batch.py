"""Local HTTP transport for batch submission, restart and reconciliation."""

from decimal import Decimal

import httpx
import pytest

from knowledge_factory.core.batch import BatchItem, BatchWorker
from knowledge_factory.core.operations import OperationBlockedError, Tariff
from knowledge_factory.core.sqlite_store import SQLiteStore

ENDPOINT = "/v1/chat/completions"
MODEL = "fixture/model-batch"
TARIFF = Tariff("fixture-v1", MODEL, 1, 1, 1)
ITEMS = [
    BatchItem(key, {"messages": [{"role": "user", "content": "fixture"}], "max_tokens": 30})
    for key in ("a", "b")
]
METADATA = {
    "id": "batch-fixture",
    "model": MODEL,
    "endpoint": ENDPOINT,
    "status": "completed",
    "usage": {"cost": "0.000000002", "is_byok": False},
}


def _transport(send):
    return httpx.Client(
        base_url="https://example.invalid/api/v1/", transport=httpx.MockTransport(send)
    )


def _ok(custom_id):
    return {
        "custom_id": custom_id,
        "response": {"status_code": 200, "body": {"text": custom_id}},
        "error": None,
    }


def _page(rows, cursor=None):
    return httpx.Response(
        200, json={"data": rows, "has_more": cursor is not None, "next_cursor": cursor}
    )


def test_known_batch_restores_cursor_and_reconciles_partial_provider_error(tmp_path):
    calls = []
    interrupted = False

    def api(request):
        nonlocal interrupted
        cursor = request.url.params.get("cursor")
        calls.append((request.method, request.url.path, cursor))
        if request.method == "POST":
            return httpx.Response(202, json={**METADATA, "status": "validating"})
        if request.url.path.endswith("/results"):
            if cursor is None:
                return _page([_ok("b")], "second")
            if not interrupted:
                interrupted = True
                raise httpx.ReadError("lost page", request=request)
            return _page([{"custom_id": "a", "response": None, "error": {"marker": "private"}}])
        return httpx.Response(200, json={"data": [METADATA], "has_more": False})

    path = tmp_path / "queue.sqlite3"
    with _transport(api) as transport, SQLiteStore(path) as db:
        worker = BatchWorker(db, transport)
        worker.ledger.configure("archive", 10_000)
        assert worker.submit("k", ENDPOINT, ITEMS, TARIFF, now=0) == "batch-fixture"
        assert worker.poll_page("k", now=1) == "submitted"
        assert worker.results("k") == {"b": {"response": {"text": "b"}}}
        assert worker.poll_page("k", now=2) == "waiting"
    with _transport(api) as transport, SQLiteStore(path) as db:
        worker = BatchWorker(db, transport)
        assert worker.submit("k", ENDPOINT, list(reversed(ITEMS)), TARIFF, now=3) == "batch-fixture"
        assert worker.poll_page("k", now=10) == "waiting"
        assert worker.poll_page("k", now=62) == "read"
        assert worker.results("k")["a"] == {"error": "provider_item_failed"}
        worker.reconcile_known("k")
        worker.reconcile_known("k")
        assert worker.ledger.totals("archive")["spent"] == 2
        assert worker.ledger.totals("archive")["reserved"] == 0
    assert [call[0] for call in calls].count("POST") == 1
    assert [cursor for method, path, cursor in calls if path.endswith("/results")] == [
        None,
        "second",
        "second",
    ]


def test_unknown_create_blocks_other_batches_until_verified_attachment(tmp_path):
    calls = []

    def api(request):
        calls.append(request.method)
        raise httpx.ReadTimeout("synthetic response lost", request=request)

    path = tmp_path / "queue.sqlite3"
    with _transport(api) as transport, SQLiteStore(path) as db:
        worker = BatchWorker(db, transport)
        worker.ledger.configure("archive", 10_000)
        with pytest.raises(OperationBlockedError, match="submission result is unknown"):
            worker.submit("k", ENDPOINT, ITEMS, TARIFF, now=0)
        reserved = worker.ledger.totals("archive")["reserved"]
        assert reserved > 0
        assert db.connection.execute("SELECT count(*) FROM batch_items").fetchone()[0] == 2
    with _transport(api) as transport, SQLiteStore(path) as db:
        worker = BatchWorker(db, transport)
        for key in ("k", "different"):
            with pytest.raises(OperationBlockedError):
                worker.submit(key, ENDPOINT, ITEMS, TARIFF, now=1)
        with pytest.raises(OperationBlockedError):
            worker.attach_confirmed("k", METADATA, confirmed_body_hash="unverified", now=1)
        fingerprint = db.connection.execute("SELECT body_hash FROM batches").fetchone()[0]
        worker.attach_confirmed("k", METADATA, confirmed_body_hash=fingerprint, now=1)
        assert worker.submit("k", ENDPOINT, ITEMS, TARIFF, now=2) == "batch-fixture"
        assert worker.ledger.totals("archive")["reserved"] == reserved
    assert calls == ["POST"]


@pytest.mark.parametrize("rows", [[_ok("a")], [_ok("a"), _ok("a")], [_ok("b"), _ok("unknown")]])
def test_incomplete_or_corrupt_page_does_not_finalize(tmp_path, rows):
    def api(request):
        return httpx.Response(202, json=METADATA) if request.method == "POST" else _page(rows)

    with _transport(api) as transport, SQLiteStore(tmp_path / "queue.sqlite3") as db:
        worker = BatchWorker(db, transport)
        worker.ledger.configure("archive", 10_000)
        worker.submit("k", ENDPOINT, ITEMS, TARIFF, now=0)
        with pytest.raises(OperationBlockedError):
            worker.poll_page("k", now=1)
        assert worker.results("k") == {}
        assert worker.ledger.totals("archive")["reserved"] > 0
        with pytest.raises(OperationBlockedError):
            worker.settle("k", METADATA)


def test_invalid_batch_is_rejected_before_reserve_and_byok_requires_invoice(tmp_path):
    seen = []

    def api(request):
        seen.append(request.method)
        return (
            httpx.Response(202, json=METADATA)
            if request.method == "POST"
            else _page([_ok("b"), _ok("a")])
        )

    with _transport(api) as transport, SQLiteStore(tmp_path / "queue.sqlite3") as db:
        worker = BatchWorker(db, transport)
        worker.ledger.configure("archive", 10_000)
        with pytest.raises(ValueError):
            worker.submit("k", ENDPOINT, [ITEMS[0], ITEMS[0]], TARIFF, now=0)
        assert seen == []
        assert worker.ledger.totals("archive")["reserved"] == 0
        worker.submit("k", ENDPOINT, ITEMS, TARIFF, now=0)
        worker.poll_page("k", now=1)
        byok = {**METADATA, "usage": {"cost": "0.000000002", "is_byok": True}}
        with pytest.raises(OperationBlockedError, match="invoice"):
            worker.settle("k", byok)
        worker.settle("k", byok, byok_invoice=Decimal("0.000000010"))
        assert worker.ledger.totals("archive")["spent"] == 12
