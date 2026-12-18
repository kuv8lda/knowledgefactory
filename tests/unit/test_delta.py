"""Cluster variants preserve new evidence and survive a crash before final checkpoint."""

import json
import time
from unittest.mock import Mock

import pytest
from test_evidence_extract import _card, _client, _source_queue

from knowledge_factory.core.operations import OperationLedger, Tariff, request_fingerprint
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.pipeline.delta import delta_step
from knowledge_factory.pipeline.evidence import ALGORITHM, Cue
from knowledge_factory.pipeline.extract import (
    EXTRACT_VERSION,
    MAX_FRAGMENT_BYTES,
    extract_step,
)
from knowledge_factory.pipeline.waves import freeze_wave


def test_variants_keep_novel_example_after_crash_and_expose_new_card_to_next_variant(
    tmp_path, monkeypatch
):
    a, b, c, d, e, alias = (f"v{i:010d}" for i in range(6))
    run = "synthetic-run"
    tariff = Tariff("fixture-v1", "fixture", 1, 1, 1)
    versions = request_fingerprint([EXTRACT_VERSION, tariff.model, ALGORITHM, MAX_FRAGMENT_BYTES])
    original = "An unchecked formula spreads through any rows that reuse the same input."
    original_card = _card(original)
    original_id = request_fingerprint(
        [a, f"fixture-revision:{a}", versions, original_card["structure"]]
    )
    rare = "The same unchecked rule reached two work shifts before the verification."
    new = "A cumulative threshold delayed feedback until the separate input set filled."
    duplicate = "This recap repeats the old example without an additional condition."
    unsupported = "This isolated variant mentions an unrelated outcome with no earlier source."
    decisions = [
        {"mechanisms": [original_card]},
        {
            "decisions": [
                {
                    "kind": "new_evidence",
                    "mechanism_id": original_id,
                    "relation": "example",
                    "context": "The failure appeared across two work shifts.",
                    "quote": {"text": rare, "timestamp": "00:00:01"},
                }
            ]
        },
        {
            "decisions": [
                {
                    "kind": "new_mechanism",
                    "mechanism": _card(
                        new,
                        statement="Accumulation delays feedback until a separate threshold is reached.",
                    ),
                }
            ]
        },
        {"decisions": [{"kind": "NO"}]},
        {
            "decisions": [
                {
                    "kind": "new_evidence",
                    "mechanism_id": "0" * 64,
                    "relation": "example",
                    "context": "Unclear relationship.",
                    "quote": {"text": unsupported, "timestamp": "00:00:01"},
                }
            ]
        },
    ]
    client, sent = _client(monkeypatch, [json.dumps(output) for output in decisions])
    path = tmp_path / "queue.sqlite3"
    with SQLiteStore(path) as db:
        ledger = OperationLedger(db)
        ledger.configure("archive", 150_000)
        for video, transcript in zip(
            (a, b, c, d, e, alias),
            (original, rare, new, duplicate, unsupported, original),
            strict=True,
        ):
            _source_queue(db, video, [Cue(0, 1.5, 5, transcript)])
        extraction = db.claim("extract", status="fetched_full", video_id=a)
        assert extraction is not None
        extract_step(db, ledger, client, extraction, tariff)
        assert db.get(a)["status"] == "extracted"
        freeze_wave(db, "first", seed="s")
        with db.connection:
            db.connection.execute(
                "INSERT INTO cluster_runs VALUES (?, 'first','fixture',2,'v','v',3)", (run,)
            )
            db.connection.executemany(
                "INSERT INTO cluster_members VALUES (?,?,?,0)",
                ((run, member, a) for member in (a, b, c, d, e)),
            )
        claim = db.claim("delta", status="fetched_full", video_id=b)
        assert claim is not None
        monkeypatch.setattr(db, "checkpoint", Mock(side_effect=RuntimeError("fixture stopped")))
        with pytest.raises(RuntimeError, match="fixture stopped"):
            delta_step(db, ledger, client, claim, tariff, run)
        assert db.connection.execute("SELECT count(*) FROM evidence_context").fetchone()[0] == 1
    with SQLiteStore(path) as db:
        ledger = OperationLedger(db)
        claim = db.claim("restart", status="fetched_full", video_id=b, now=time.time() + 1801)
        assert claim is not None
        delta_step(db, ledger, client, claim, tariff, run)
        assert sent.call_count == 2
        for video in (c, d, e):
            claim = db.claim("delta", status="fetched_full", video_id=video)
            assert claim is not None
            delta_step(db, ledger, client, claim, tariff, run)
        assert sent.call_count == 5
        assert db.get(alias)["status"] == "fetched_full"
        assert db.get(d)["status"] == "extracted"
        assert db.get(e)["status"] == "failed"
        assert db.connection.execute("SELECT count(*) FROM mechanisms").fetchone()[0] == 2
        assert db.connection.execute("SELECT count(*) FROM evidence_proofs").fetchone()[0] == 3
        assert db.connection.execute("SELECT count(*) FROM evidence_context").fetchone()[0] == 1
        assert [
            row[0]
            for row in db.connection.execute("SELECT kind FROM delta_decisions ORDER BY video_id")
        ] == ["new_evidence", "new_mechanism", "NO", "unresolved"]
        assert db.connection.execute("PRAGMA foreign_key_check").fetchall() == []
        following = json.loads(sent.call_args_list[3].kwargs["messages"][-1]["content"])
        assert len(following["mechanisms"]) == 2
        assert ledger.totals("archive")["spent"] == 5
