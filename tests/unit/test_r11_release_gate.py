"""Supplemental synthetic regression: no provider calls, no live data."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

from test_evidence_extract import _card, _client, _source_queue

from knowledge_factory.core.config import AnnotationSettings, AppSettings
from knowledge_factory.core.llm import LlmClient
from knowledge_factory.core.operations import OperationLedger, Tariff
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.pipeline import extract
from knowledge_factory.pipeline.evidence import Cue
from knowledge_factory.pipeline.quick import quick_step


def test_recovery_atomic_rollback_with_missing_grounded_fragment(tmp_path, monkeypatch):
    quote = "The unchecked formula spreads the error as every following row copies it."
    a = Cue(0, 1, 2, quote + " Independent fixture filler." * 150)
    b = Cue(1, 3, 4, "An entirely separate second fragment." + " Other fixture filler." * 180)
    assert len(list(extract.cue_fragments([a, b]))) == 2
    mixed = json.dumps(
        {"mechanisms": [_card(quote), {**_card(quote), "mechanism": "one two three four"}]}
    )
    client, sent = _client(monkeypatch, [mixed, mixed, "bad JSON", "bad JSON"])
    tariff = Tariff("fixture", "fixture", 1, 1, 1)
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        _source_queue(db, "abcdefghijk", [a, b])
        ledger = OperationLedger(db)
        ledger.configure("archive", 100_000)
        with monkeypatch.context() as old:
            old.setattr(extract, "EXTRACT_VERSION", "mechanisms-v2")
            old.setattr(extract, "_salvage", lambda content: (None, 0))
            for _ in range(2):
                claim = db.claim("extract", status="fetched_full")
                assert claim is not None
                extract.extract_step(db, ledger, client, claim, tariff)
        assert db.get("abcdefghijk")["status"] == "failed"
        version = db.connection.execute("SELECT version FROM extraction_fragments").fetchone()[0]
        before = ledger.totals("archive")
        assert not extract.recover_settled_extract_failure(db, "abcdefghijk", version)
        assert db.get("abcdefghijk")["status"] == "failed"
        assert db.connection.execute("SELECT COUNT(*) FROM mechanisms").fetchone()[0] == 0
        assert (
            db.connection.execute(
                "SELECT COUNT(*) FROM extraction_fragments WHERE status='failed_raw'"
            ).fetchone()[0]
            == 2
        )
        assert ledger.totals("archive") == before
    assert sent.call_count == 4


def test_length_repair_budget_cannot_send_or_duplicate_first_charge(tmp_path, monkeypatch):
    client = LlmClient(AppSettings(OPENROUTER_API_KEY="synthetic"))
    client._throttle = lambda: None
    content = json.dumps(
        {
            "annotation": "Fixture statement.",
            "domain": "other",
            "tags": ["fixture"],
            "relevance": 1,
            "quality": "low",
        }
    )
    responses = [
        {
            "id": "r11-length",
            "usage": {"cost": "0.000000001", "is_byok": False},
            "choices": [{"finish_reason": "length", "message": {"content": '{"domain":'}}],
        },
        {
            "id": "r11-repair",
            "usage": {"cost": "0.000000001", "is_byok": False},
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
        },
    ]
    send = Mock(side_effect=[SimpleNamespace(model_dump=lambda r=r: r) for r in responses])
    monkeypatch.setattr(
        client.client,
        "with_options",
        lambda **kw: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=send))
        ),
    )
    path = tmp_path / "queue.sqlite3"
    tariff = Tariff("fixture", "fixture", 1, 1, 1_000_000)
    config = AnnotationSettings(max_chars=400)
    with SQLiteStore(path) as db:
        db.enqueue("abcdefghijk")
        claim = db.claim("fetch", status="pending")
        assert claim is not None
        db.checkpoint_fetch(
            claim,
            {"transcript_sha256": "fixture", "transcript_status": "ready"},
            [{"cue_index": 0, "start_sec": 1, "end_sec": 2, "text": "Fixture text."}],
        )
        ledger = OperationLedger(db)
        ledger.configure("archive", 1)
        claim = db.claim("quick", status="fetched")
        assert claim is not None
        quick_step(db, ledger, client, claim, tariff, config)
        assert db.get("abcdefghijk")["status"] == "fetched"
        assert send.call_count == 1
        assert ledger.totals("archive")["spent"] == 1
    with SQLiteStore(path) as db:
        ledger = OperationLedger(db)
        # Explicit synthetic authorization for second attempt, not a live budget increase.
        ledger.configure("archive", 2)
        claim = db.claim("quick", status="fetched", now=10**10)
        assert claim is not None
        quick_step(db, ledger, client, claim, tariff, config)
        assert db.get("abcdefghijk")["status"] == "quick_done"
        assert ledger.totals("archive")["spent"] == 2
    assert send.call_count == 2
    assert [c.kwargs["max_tokens"] for c in send.call_args_list] == [300, 600]
