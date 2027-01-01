"""Synthetic same-cluster adversarial acceptance; no real source/model replies."""

import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_evidence_extract import _card, _client, _source_queue

from knowledge_factory.core.config import AppSettings
from knowledge_factory.core.llm import LlmClient
from knowledge_factory.core.operations import OperationLedger, Tariff, request_fingerprint
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.pipeline.delta import delta_step
from knowledge_factory.pipeline.digest import _cards
from knowledge_factory.pipeline.evidence import ALGORITHM, Cue
from knowledge_factory.pipeline.extract import EXTRACT_VERSION, MAX_FRAGMENT_BYTES, extract_step
from knowledge_factory.pipeline.waves import freeze_wave

REP = "v0000000000"
VARIANT = "v0000000001"
RUN = "synthetic-r14-cluster"
ORIGINAL = "An unchecked formula spreads through any rows that reuse the same input."
EXAMPLE = "The same unchecked rule reached two work shifts before the verification."
TARIFF = Tariff("fixture-r14", "fixture", 1, 1, 1)


def _mechanism_id():
    version = request_fingerprint([EXTRACT_VERSION, TARIFF.model, ALGORITHM, MAX_FRAGMENT_BYTES])
    return request_fingerprint(
        [REP, f"fixture-revision:{REP}", version, _card(ORIGINAL)["structure"]]
    )


def _setup(db, ledger, client):
    ledger.configure("archive", 150_000)
    _source_queue(db, REP, [Cue(0, 1.5, 5, ORIGINAL)])
    _source_queue(db, VARIANT, [Cue(0, 1.5, 5, EXAMPLE)])
    claim = db.claim("extract", status="fetched_full", video_id=REP)
    assert claim is not None
    extract_step(db, ledger, client, claim, TARIFF)
    assert db.get(REP)["status"] == "extracted"
    freeze_wave(db, "first", seed="r14")
    with db.connection:
        db.connection.execute(
            "INSERT INTO cluster_runs VALUES (?, 'first','fixture',2,'v','v',3)", (RUN,)
        )
        db.connection.executemany(
            "INSERT INTO cluster_members VALUES (?,?,?,0)",
            [(RUN, REP, REP), (RUN, VARIANT, REP)],
        )


def _evidence(*, quote=EXAMPLE, context="The same failure appeared across two work shifts."):
    return {
        "kind": "new_evidence",
        "mechanism_id": _mechanism_id(),
        "relation": "example",
        "context": context,
        "quote": {"text": quote, "timestamp": "00:00:01"},
    }


def _scripted_client(monkeypatch, outputs):
    client = LlmClient(AppSettings(OPENROUTER_API_KEY="synthetic"))
    client._throttle = lambda: None
    response_bodies = [
        {
            "id": f"synthetic-r14-{i}",
            "usage": {"cost": "0.000000001", "is_byok": False},
            "choices": [{"finish_reason": finish, "message": {"content": json.dumps(body)}}],
        }
        for i, (finish, body) in enumerate(outputs)
    ]
    send = Mock(
        side_effect=[
            SimpleNamespace(model_dump=lambda response=response: response)
            for response in response_bodies
        ]
    )
    monkeypatch.setattr(
        client.client,
        "with_options",
        lambda **kw: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=send))
        ),
    )
    return client, send


def test_delta_length_repair_and_crash_resume_uses_settled_receipt_once(tmp_path, monkeypatch):
    client, sent = _scripted_client(
        monkeypatch,
        [
            ("stop", {"mechanisms": [_card(ORIGINAL)]}),
            # A syntactically complete NO is still unsafe when the provider says length.
            ("length", {"decisions": [{"kind": "NO"}]}),
            ("stop", {"decisions": [_evidence()]}),
        ],
    )
    path = tmp_path / "queue.sqlite3"
    with SQLiteStore(path) as db:
        ledger = OperationLedger(db)
        _setup(db, ledger, client)
        claim = db.claim("delta", status="fetched_full", video_id=VARIANT)
        assert claim is not None
        with monkeypatch.context() as crashing:
            crashing.setattr(db, "checkpoint", Mock(side_effect=RuntimeError("fixture crash")))
            with pytest.raises(RuntimeError, match="fixture crash"):
                delta_step(db, ledger, client, claim, TARIFF, RUN)
        assert sent.call_count == 3
        assert ledger.totals("archive")["spent"] == 3
        assert db.connection.execute("SELECT COUNT(*) FROM evidence_context").fetchone()[0] == 1
        assert db.get(VARIANT)["status"] == "fetched_full"
    with SQLiteStore(path) as db:
        ledger = OperationLedger(db)
        claim = db.claim(
            "delta-resume", status="fetched_full", video_id=VARIANT, now=time.time() + 1801
        )
        assert claim is not None
        delta_step(db, ledger, client, claim, TARIFF, RUN)
        assert db.get(VARIANT)["status"] == "extracted"
        assert ledger.totals("archive")["spent"] == 3
        assert sent.call_count == 3
        assert db.connection.execute("SELECT COUNT(*) FROM evidence_context").fetchone()[0] == 1
        assert db.connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert {source.video_id for card in _cards(db) for source in card.sources} == {REP, VARIANT}


def test_delta_unsupported_number_and_foreign_quote_hold_partial_source_out_of_digest(
    tmp_path, monkeypatch
):
    unsupported = _evidence(context="The same failure affected 777 work shifts.")
    foreign = _evidence(quote="A separate and unrelated source includes a different sentence.")
    novel = _card(EXAMPLE, statement="Independent feedback changes the threshold for later work.")
    novel["preconditions"] = ["Exactly 700 rows follow"]
    replies = [
        {"mechanisms": [_card(ORIGINAL)]},
        {
            "decisions": [
                _evidence(),
                unsupported,
                foreign,
                {"kind": "new_mechanism", "mechanism": novel},
            ]
        },
    ]
    client, sent = _client(monkeypatch, [json.dumps(r) for r in replies])
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        ledger = OperationLedger(db)
        _setup(db, ledger, client)
        claim = db.claim("delta", status="fetched_full", video_id=VARIANT)
        assert claim is not None
        delta_step(db, ledger, client, claim, TARIFF, RUN)
        assert db.get(VARIANT)["status"] == "failed"
        assert db.get(VARIANT)["last_error"] == "parse_error"
        assert db.connection.execute("SELECT COUNT(*) FROM mechanisms").fetchone()[0] == 1
        assert db.connection.execute("SELECT COUNT(*) FROM evidence_context").fetchone()[0] == 1
        assert tuple(
            db.connection.execute(
                "SELECT accepted,rejected FROM extraction_fragments WHERE stage='delta'"
            ).fetchone()
        ) == (1, 3)
        assert {source.video_id for card in _cards(db) for source in card.sources} == {REP}
        assert ledger.totals("archive")["spent"] == 2
        assert db.connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert sent.call_count == 2
