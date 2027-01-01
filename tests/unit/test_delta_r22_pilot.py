"""R22 offline pilot fixtures: actual KF documentation, not real YouTube or model replies.

The source passages are verbatim from the repository at the R14 base. Identifiers,
timestamps, cluster membership and provider responses are deliberately synthetic.
"""

import json
import time

import httpx
import pytest
from openai import APITimeoutError, NotFoundError
from test_evidence_extract import _card, _client, _source_queue

from knowledge_factory.core.operations import OperationLedger, Tariff, request_fingerprint
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.pipeline.delta import delta_step
from knowledge_factory.pipeline.digest import _cards
from knowledge_factory.pipeline.evidence import ALGORITHM, Cue
from knowledge_factory.pipeline.extract import EXTRACT_VERSION, MAX_FRAGMENT_BYTES, extract_step
from knowledge_factory.pipeline.waves import freeze_wave

REP = "r2200000000"
VARIANT = "r2200000001"
RUN = "r22-kuv8lda-doc-fixture"
# AGENTS.md point 6.
SOURCE_A = "Неизвестный результат не отправляй повторно."
# docs/handoff/05-ACCEPTANCE.md, section "Эксплуатация".
SOURCE_B = (
    "После восстановления старой копии не перепосылать внешние действия за утраченный интервал "
    "без сверки."
)
TARIFF = Tariff("test-r22", "fixture-r22", 1, 1, 1)
STRUCTURE = "Withholding ambiguous external retries prevents duplicate submissions."


def _source_card():
    card = _card(SOURCE_A, statement=STRUCTURE)
    card["mechanism"] = "Retry fencing"
    card["preconditions"] = ["The previous submission outcome is unknown"]
    card["failure_modes"] = ["Resending before independent reconciliation"]
    return card


def _setup(db, ledger, client):
    ledger.configure("archive", 150_000)
    _source_queue(db, REP, [Cue(0, 1.5, 5, SOURCE_A)])
    _source_queue(db, VARIANT, [Cue(0, 12.5, 19, SOURCE_B)])
    claim = db.claim("extract-r22", status="fetched_full", video_id=REP)
    assert claim is not None
    extract_step(db, ledger, client, claim, TARIFF)
    assert db.get(REP)["status"] == "extracted"
    freeze_wave(db, "first", seed="r22")
    with db.connection:
        db.connection.execute(
            "INSERT INTO cluster_runs VALUES (?, 'first','fixture',2,'v','v',3)", (RUN,)
        )
        db.connection.executemany(
            "INSERT INTO cluster_members VALUES (?,?,?,0)",
            [(RUN, REP, REP), (RUN, VARIANT, REP)],
        )


def _decision():
    version = request_fingerprint([EXTRACT_VERSION, TARIFF.model, ALGORITHM, MAX_FRAGMENT_BYTES])
    mechanism_id = request_fingerprint([REP, f"fixture-revision:{REP}", version, STRUCTURE])
    return {
        "kind": "new_evidence",
        "mechanism_id": mechanism_id,
        "relation": "refinement",
        "context": "After restoring an earlier copy, reconcile the lost interval before resending.",
        "quote": {"text": SOURCE_B, "timestamp": "00:00:12"},
    }


def _claim(db, *, resumed=False):
    claim = db.claim(
        "delta-r22",
        status="fetched_full",
        video_id=VARIANT,
        now=time.time() + 1801 if resumed else None,
    )
    assert claim is not None
    return claim


def _source_ids(db):
    return {source.video_id for card in _cards(db) for source in card.sources}


def test_doc_delta_invalid_json_repair_preserves_actual_passage(tmp_path, monkeypatch):
    client, sent = _client(
        monkeypatch,
        [
            json.dumps({"mechanisms": [_source_card()]}),
            '{"decisions": [',
            json.dumps({"decisions": [_decision()]}),
        ],
    )
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        ledger = OperationLedger(db)
        _setup(db, ledger, client)
        delta_step(db, ledger, client, _claim(db), TARIFF, RUN)
        assert db.get(VARIANT)["status"] == "extracted"
        assert _source_ids(db) == {REP, VARIANT}
        source = next(s for card in _cards(db) for s in card.sources if s.video_id == VARIANT)
        assert source.start == 12.5
        assert source.end == 19
        proof = db.connection.execute(
            "SELECT quote FROM evidence_proofs WHERE video_id=?", (VARIANT,)
        ).fetchone()[0]
        assert proof.rstrip(".") == SOURCE_B.rstrip(".")
        assert ledger.totals("archive") == {"spent": 3, "reserved": 0, "ordinary": 3}
        assert db.connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert sent.call_count == 3


def test_doc_delta_two_invalid_replies_are_quarantined(tmp_path, monkeypatch):
    client, sent = _client(
        monkeypatch,
        [
            json.dumps({"mechanisms": [_source_card()]}),
            '{"decisions": [',
            '{"decisions": [{"kind": "NO"}, {"kind": "NO"}]}',
        ],
    )
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        ledger = OperationLedger(db)
        _setup(db, ledger, client)
        delta_step(db, ledger, client, _claim(db), TARIFF, RUN)
        assert db.get(VARIANT)["status"] == "failed"
        assert db.get(VARIANT)["last_error"] == "parse_error"
        assert _source_ids(db) == {REP}
        assert ledger.totals("archive") == {"spent": 3, "reserved": 0, "ordinary": 3}
    assert sent.call_count == 3


@pytest.mark.parametrize("failure", ["invalid_model", "unknown", "budget"])
def test_doc_delta_reopen_preserves_failure_fence(tmp_path, monkeypatch, failure):
    client, sent = _client(monkeypatch, [json.dumps({"mechanisms": [_source_card()]})])
    path = tmp_path / "queue.sqlite3"
    request = httpx.Request("POST", "https://example.invalid")
    with SQLiteStore(path) as db:
        ledger = OperationLedger(db)
        _setup(db, ledger, client)
        if failure == "budget":
            ledger.configure("archive", 1)
            sent.side_effect = AssertionError("budget must block transport")
        elif failure == "invalid_model":
            sent.side_effect = NotFoundError(
                "synthetic model rejection",
                response=httpx.Response(404, request=request),
                body={},
            )
        else:
            sent.side_effect = APITimeoutError(request=request)
        delta_step(db, ledger, client, _claim(db), TARIFF, RUN)
        assert db.get(VARIANT)["status"] == "fetched_full"
        assert _source_ids(db) == {REP}
        initial = ledger.totals("archive")
        assert initial["spent"] == 1
        assert (initial["reserved"] > 0) == (failure == "unknown")
        delta = db.connection.execute(
            "SELECT state,rejection_code FROM operations WHERE stage='delta'"
        ).fetchone()
        if failure == "budget":
            assert delta is None
        elif failure == "invalid_model":
            assert tuple(delta) == ("rejected", 404)
        else:
            assert delta["state"] == "unknown"
    calls = 1 if failure == "budget" else 2
    assert sent.call_count == calls
    with SQLiteStore(path) as db:
        ledger = OperationLedger(db)
        delta_step(db, ledger, client, _claim(db, resumed=True), TARIFF, RUN)
        assert db.get(VARIANT)["status"] == "fetched_full"
        assert _source_ids(db) == {REP}
        assert ledger.totals("archive") == initial
        assert db.connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert sent.call_count == calls
