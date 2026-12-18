"""One local-date issue from verified evidence with a private attention profile."""

import json
from datetime import UTC, date, datetime, timedelta

import pytest
from test_evidence_extract import _card, _client, _source_queue

from knowledge_factory.core.operations import OperationLedger, Tariff
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.pipeline.digest import AttentionProfile, Goal, assess_card, freeze_digest
from knowledge_factory.pipeline.evidence import Cue
from knowledge_factory.pipeline.extract import extract_step

START = datetime(2026, 1, 15, 20, tzinfo=UTC)
VIDEO = "abcdefghijk"
PRIVATE = "PRIVATE_SYNTHETIC_ATTENTION_MARKER"


def _profile(domain, day=date(2026, 1, 1)):
    return AttentionProfile(
        updated_on=day, goals=[Goal(domain=domain, goal=f"{PRIVATE} {i}") for i in range(3)]
    )


def _facts(db, monkeypatch, domains):
    outputs = []
    transcripts = []
    for domain in domains:
        transcript = (
            f"A {domain} example shows feedback arriving after the work was already repeated."
        )
        transcripts.append(transcript)
        card = _card(
            transcript, statement=f"Delayed feedback lets the same error spread in {domain} work."
        )
        card["domain"] = domain
        outputs.append(json.dumps({"mechanisms": [card]}))
    client, _ = _client(monkeypatch, outputs)
    ledger = OperationLedger(db)
    ledger.configure("archive", 100_000)
    tariff = Tariff("fixture-v1", "fixture", 1, 1, 1)
    for i, transcript in enumerate(transcripts):
        video = VIDEO if i == 0 else f"v{i:010d}"
        _source_queue(db, video, [Cue(0, 1.5, 6, transcript)])
        claim = db.claim("extract", status="fetched_full", video_id=video)
        assert claim is not None
        extract_step(db, ledger, client, claim, tariff)
    with db.connection:
        db.connection.execute("UPDATE evidence_proofs SET checked_at=?", (START.timestamp(),))


def _issue(db, ident):
    return db.connection.execute(
        "SELECT * FROM daily_digests WHERE issue_id=?", (ident,)
    ).fetchone()


def test_two_profiles_change_ranking_without_reprocessing_and_preserve_private_data(
    tmp_path, monkeypatch
):
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        _facts(db, monkeypatch, ("finance", "fitness", "other"))
        a = freeze_digest(db, _profile("finance"), "Europe/Moscow", now=START)
        assert a.status == "ready" and not a.alert_due
        row = _issue(db, a.issue_id)
        public = json.loads(row["public_json"])
        assert 500 <= len(row["script"].split()) <= 750
        assert public["cards"][0]["domain"] == "finance"
        assert public["cards"][0]["evidence"]["url"].endswith(f"v={VIDEO}&t=1s")
        assert 2 <= len(public["reading"]) <= 3
        assert public["transfer_question"]
        assert PRIVATE not in row["public_json"] + row["script"] + row["weekly_json"]
        week = json.loads(row["weekly_json"])
        assert week["source_count"] == 3
        assert all(domain["density"] == pytest.approx(1 / 3) for domain in week["domains"])
        assert freeze_digest(db, _profile("fitness"), "Europe/Moscow", now=START) == a
        b = freeze_digest(db, _profile("fitness"), "Europe/Moscow", now=START + timedelta(days=1))
        assert b.status == "ready" and b.alert_due
        row = _issue(db, b.issue_id)
        assert json.loads(row["public_json"])["cards"][0]["domain"] == "fitness"
        assert row["script"].startswith("Attention profile last updated 15 days ago.")
        assert row["weekly_json"] is None
        assert db.connection.execute("SELECT count(*) FROM mechanisms").fetchone()[0] == 3
        assert db.connection.execute("SELECT count(*) FROM extraction_fragments").fetchone()[0] == 3
        assert db.connection.execute("SELECT count(*) FROM owner_assessments").fetchone()[0] == 0
        assess_card(db, public["cards"][0]["id"], "accepted", read=True)
        assert db.connection.execute("SELECT read FROM owner_assessments").fetchone()[0] == 1


def test_missing_or_dated_profile_alerts_and_no_material(tmp_path):
    path = tmp_path / "queue.sqlite3"
    with SQLiteStore(path) as db:
        missing = freeze_digest(db, None, "UTC", now=START)
        assert missing.status == "profile_missing" and missing.alert_due
        assert (
            freeze_digest(db, _profile("other", date(2026, 2, 1)), "UTC", now=START).status
            == "invalid_profile"
        )
        assert freeze_digest(db, _profile("other"), "UTC", now=START).status == "no_material"
        assert db.connection.execute("SELECT count(*) FROM daily_digests").fetchone()[0] == 0
    with SQLiteStore(path) as db:
        assert not freeze_digest(db, None, "UTC", now=START + timedelta(days=6)).alert_due
        assert freeze_digest(db, None, "UTC", now=START + timedelta(days=7)).alert_due


def test_one_source_transfers_never_invented_and_rejected_card_remains_in_catalog(
    tmp_path, monkeypatch
):
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        _facts(db, monkeypatch, ("other",))
        issue = freeze_digest(db, _profile("other"), "UTC", now=START)
        public = json.loads(_issue(db, issue.issue_id)["public_json"])
        assert len(public["cards"]) == len(public["reading"]) == 1
        assert public["reading_shortfall"] == 1 and public["transfer_question"] is None
        assess_card(db, public["cards"][0]["id"], "rejected", read=False)
        assert (
            freeze_digest(db, _profile("other"), "UTC", now=START + timedelta(days=1)).status
            == "no_material"
        )
        assert db.connection.execute("SELECT count(*) FROM mechanisms").fetchone()[0] == 1


def test_counterexample_alone_is_not_a_supporting_source(tmp_path, monkeypatch):
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        _facts(db, monkeypatch, ("finance",))
        with db.connection:
            db.connection.execute(
                "INSERT INTO evidence_context SELECT mechanism_id,video_id,revision,first_cue,"
                "quote,'counterexample','Contradicts the claim' FROM evidence_proofs"
            )
        assert freeze_digest(db, _profile("finance"), "UTC", now=START).status == "no_material"


def test_older_proofs_stay_in_history_but_out_of_fresh_results(tmp_path, monkeypatch):
    from knowledge_factory.future.research import search_corpus

    path = tmp_path / "queue.sqlite3"
    with SQLiteStore(path) as db:
        _facts(db, monkeypatch, ("finance",))
        with db.connection:
            db.connection.execute("UPDATE evidence_proofs SET algorithm='cue-quote-v1'")
        assert freeze_digest(db, _profile("finance"), "UTC", now=START).status == "no_material"
        assert not search_corpus(path, "feedback")
        assert db.connection.execute("SELECT count(*) FROM evidence_proofs").fetchone()[0] == 1
