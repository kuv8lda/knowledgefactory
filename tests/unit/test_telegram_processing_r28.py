"""R28 durable offline processing on the existing authorised Telegram sidecar."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from unittest.mock import Mock

import pytest

from knowledge_factory.ingest import telegram_intake
from knowledge_factory.ingest.telegram_intake import ApprovedTelegramSource, TelegramIntakeStore
from knowledge_factory.pipeline import telegram_processing
from knowledge_factory.pipeline.telegram_processing import TelegramTextProcessor
from knowledge_factory.pipeline.telegram_text_preview import ScriptedTextReply

CHANNEL = 987654321
APPROVED = ApprovedTelegramSource(CHANNEL, "DemoNews", "fixture-r28", True)
QUOTE = "An unchecked estimate formula spreads an error to every row copying it."
QUICK = json.dumps(
    {
        "annotation": "Check the original estimate.",
        "domain": "other",
        "tags": ["verification"],
        "relevance": 3,
        "quality": "medium",
    }
)


def _export(*texts):
    return json.dumps(
        {
            "id": CHANNEL,
            "type": "public_channel",
            "messages": [
                {"id": i, "type": "message", "date_unixtime": "1798761600", "text": text}
                for i, text in enumerate(texts, 1)
            ],
        }
    ).encode()


def _reply(claim):
    quote = claim.source.text
    return ScriptedTextReply(
        claim.source.revision_sha256,
        QUICK,
        json.dumps(
            {
                "mechanisms": [
                    {
                        "mechanism": "Error propagation",
                        "structure": "Reusing an unchecked input spreads its error through work.",
                        "domain": "other",
                        "preconditions": ["Later work reuses the input"],
                        "failure_modes": ["An independent check catches it"],
                        "claim_type": "causal_claim",
                        "causal_status": "claimed",
                        "quotes": [{"text": quote, "start_char": 0, "end_char": len(quote)}],
                    }
                ]
            }
        ),
    )


@pytest.fixture
def sidecar(tmp_path):
    tmp_path.chmod(0o700)
    directory = tmp_path / "intake"
    directory.mkdir(mode=0o700)
    return directory / "telegram.sqlite3"


def _seed(sidecar, *texts):
    with TelegramIntakeStore(sidecar) as intake:
        intake.import_public_export(_export(*texts), approval=APPROVED)


def test_two_connections_reclaim_expired_lease_and_fence_old_owner(sidecar):
    _seed(sidecar, QUOTE)
    with TelegramIntakeStore(sidecar) as first, TelegramIntakeStore(sidecar) as second:
        a, b = TelegramTextProcessor(first), TelegramTextProcessor(second)
        old = a.claim(approval=APPROVED, owner="worker-a", now=100, lease_seconds=10)
        assert old is not None
        assert b.claim(approval=APPROVED, owner="worker-b", now=109) is None
        new = b.claim(approval=APPROVED, owner="worker-b", now=110)
        assert new is not None and new.job_id == old.job_id and new.token == old.token + 1
        with pytest.raises(ValueError, match="lost or expired"):
            a.process(approval=APPROVED, claim=old, reply=_reply(old), now=111)
        receipt = b.process(approval=APPROVED, claim=new, reply=_reply(new), now=111)
        outcome = json.loads(receipt.outcome_json)
        assert outcome["status"] == "ready" and outcome["mode"] == "scripted_offline"
        assert outcome["source_key"] == f"telegram:{CHANNEL}:1"
        assert outcome["cards"][0]["citations"][0]["source_url"] == "https://t.me/demonews/1"
        assert outcome["cards"][0]["citations"][0]["quote"]["start_char"] == 0
        assert a.claim(approval=APPROVED, owner="worker-a", now=112) is None
        assert b.receipts(approval=APPROVED) == (receipt,)


def test_reopen_after_lease_loss_and_settled_replay_without_revalidation(sidecar, monkeypatch):
    _seed(sidecar, QUOTE)
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        abandoned = processor.claim(approval=APPROVED, owner="crashed", now=100, lease_seconds=5)
        assert abandoned is not None
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        with pytest.raises(ValueError, match="lost or expired"):
            processor.process(approval=APPROVED, claim=abandoned, reply=_reply(abandoned), now=105)
        claim = processor.claim(approval=APPROVED, owner="resume", now=106)
        assert claim is not None and claim.token == abandoned.token + 1
        reply = _reply(claim)
        receipt = processor.process(approval=APPROVED, claim=claim, reply=reply, now=107)
    blocked = Mock(side_effect=AssertionError("settled replay must not revalidate"))
    monkeypatch.setattr(telegram_processing, "_preview", blocked)
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        assert processor.process(approval=APPROVED, claim=claim, reply=reply, now=1000) == receipt
        with pytest.raises(ValueError, match="conflicting scripted processing replay"):
            processor.process(
                approval=APPROVED, claim=claim, reply=replace(reply, extract_json="{}"), now=1000
            )
        assert processor.receipts(approval=APPROVED) == (receipt,)
        assert intake._db.execute("SELECT COUNT(*) FROM telegram_processing").fetchone()[0] == 1
    blocked.assert_not_called()


def test_receipt_write_failure_leaves_no_partial_result_and_reclaims(sidecar):
    _seed(sidecar, QUOTE)
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        old = processor.claim(approval=APPROVED, owner="crash", now=100, lease_seconds=10)
        assert old is not None
        intake._db.execute(
            """
            CREATE TEMP TRIGGER fixture_abort BEFORE UPDATE ON telegram_processing
            WHEN NEW.state='settled' BEGIN SELECT RAISE(ABORT,'fixture commit abort'); END
            """
        )
        with pytest.raises(sqlite3.IntegrityError, match="fixture commit abort"):
            processor.process(approval=APPROVED, claim=old, reply=_reply(old), now=101)
        row = intake._db.execute(
            "SELECT state,request_sha256,receipt_sha256,outcome_json FROM telegram_processing"
        ).fetchone()
        assert tuple(row) == ("leased", None, None, None)
        assert not processor.receipts(approval=APPROVED)
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        claim = processor.claim(approval=APPROVED, owner="resume", now=110)
        assert claim is not None and claim.token == old.token + 1
        receipt = processor.process(approval=APPROVED, claim=claim, reply=_reply(claim), now=111)
        assert processor.receipts(approval=APPROVED) == (receipt,)
        assert intake._db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_edit_during_validation_fences_commit_and_persists_conflict(sidecar, monkeypatch):
    _seed(sidecar, QUOTE)
    original = telegram_processing._preview
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        claim = processor.claim(approval=APPROVED, owner="worker", now=100)
        assert claim is not None

        def edit_during_preview(source, reply):
            result = original(source, reply)
            intake.import_public_export(_export("Edited public message"), approval=APPROVED)
            return result

        monkeypatch.setattr(telegram_processing, "_preview", edit_during_preview)
        with pytest.raises(ValueError, match="lost or expired"):
            processor.process(approval=APPROVED, claim=claim, reply=_reply(claim), now=101)
        assert not processor.receipts(approval=APPROVED)
        assert processor.claim(approval=APPROVED, owner="later", now=1000) is None
        assert intake.status(approval=APPROVED).conflicted == 1
        row = intake._db.execute(
            "SELECT state,lease_until,receipt_sha256 FROM telegram_processing"
        ).fetchone()
        assert tuple(row) == ("blocked", None, None)


def test_settled_old_revision_is_not_exposed_after_edit(sidecar):
    _seed(sidecar, QUOTE)
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        claim = processor.claim(approval=APPROVED, owner="worker", now=100)
        assert claim is not None
        processor.process(approval=APPROVED, claim=claim, reply=_reply(claim), now=101)
        intake.import_public_export(_export("Edited public message"), approval=APPROVED)
        assert not processor.receipts(approval=APPROVED)
        with pytest.raises(ValueError, match="lost or expired"):
            processor.process(approval=APPROVED, claim=claim, reply=_reply(claim), now=102)
        assert (
            intake._db.execute(
                "SELECT COUNT(*) FROM telegram_processing WHERE state='settled'"
            ).fetchone()[0]
            == 1
        )


def test_persistent_revocation_blocks_active_and_settled_results(sidecar):
    _seed(sidecar, QUOTE, QUOTE + " Additional public context.")
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        first = processor.claim(approval=APPROVED, owner="worker", now=100)
        assert first is not None
        processor.process(approval=APPROVED, claim=first, reply=_reply(first), now=101)
        second = processor.claim(approval=APPROVED, owner="worker", now=102)
        assert second is not None
        revoked = replace(APPROVED, allow_offline_text=False)
        intake.fence_source(revoked=revoked)
        intake.fence_source(revoked=revoked)
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        with pytest.raises(ValueError, match="source is fenced"):
            processor.process(approval=APPROVED, claim=second, reply=_reply(second), now=103)
        with pytest.raises(ValueError, match="source is fenced"):
            processor.receipts(approval=APPROVED)
        with pytest.raises(ValueError, match="source is fenced"):
            processor.claim(approval=APPROVED, owner="worker", now=1000)
        with pytest.raises(ValueError, match="source is fenced"):
            intake.ready_sources(approval=APPROVED)
        with pytest.raises(ValueError, match="source is fenced"):
            intake.import_public_export(_export(QUOTE), approval=APPROVED)
        assert {row[0] for row in intake._db.execute("SELECT state FROM telegram_processing")} == {
            "settled",
            "blocked",
        }


def test_additive_migration_from_v1_sidecar_preserves_records(sidecar):
    digest = hashlib.sha256(QUOTE.encode()).hexdigest()
    with closing(sqlite3.connect(sidecar)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        for statement in telegram_intake._SCHEMA:
            db.execute(statement)
        db.execute(f"PRAGMA application_id={telegram_intake._APPLICATION_ID}")
        db.execute("PRAGMA user_version=1")
        db.execute(
            "INSERT INTO telegram_sources VALUES (?,?,?)",
            (CHANNEL, "demonews", APPROVED.approval_ref),
        )
        db.execute("INSERT INTO telegram_messages VALUES (?,?,?,'ready')", (CHANNEL, 7, 1798761600))
        db.execute("INSERT INTO telegram_revisions VALUES (?,?,?,?)", (CHANNEL, 7, digest, QUOTE))
    sidecar.chmod(0o600)
    with TelegramIntakeStore(sidecar) as intake:
        assert intake._db.execute("PRAGMA user_version").fetchone()[0] == 2
        before = intake.ready_sources(approval=APPROVED)[0]
        assert before.identity.stable_key == f"telegram:{CHANNEL}:7"
        assert before.revision_sha256 == digest and before.text == QUOTE
        processor = TelegramTextProcessor(intake)
        claim = processor.claim(approval=APPROVED, owner="migrated", now=100)
        assert claim is not None and claim.source == before
        processor.process(approval=APPROVED, claim=claim, reply=_reply(claim), now=101)
        assert intake.ready_sources(approval=APPROVED) == (before,)
        assert intake._db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_revoked_changed_and_tampered_claims_fail_closed(sidecar):
    _seed(sidecar, QUOTE)
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        claim = processor.claim(approval=APPROVED, owner="worker", now=100)
        assert claim is not None
        for approval in (
            replace(APPROVED, allow_offline_text=False),
            replace(APPROVED, verified_public_username="ChangedAlias"),
            replace(APPROVED, approval_ref="changed-ref"),
        ):
            with pytest.raises(ValueError):
                processor.process(approval=approval, claim=claim, reply=_reply(claim), now=101)
        for bad in (
            replace(claim, token=True),
            replace(claim, token=claim.token + 1),
            replace(claim, owner="other"),
            replace(claim, source=replace(claim.source, text="Tampered")),
        ):
            with pytest.raises(ValueError):
                processor.process(approval=APPROVED, claim=bad, reply=_reply(claim), now=101)
        assert not processor.receipts(approval=APPROVED)
        processor.process(approval=APPROVED, claim=claim, reply=_reply(claim), now=101)


def test_stale_and_oversize_fixtures_do_not_settle_then_valid_reply_works(sidecar):
    _seed(sidecar, QUOTE)
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        claim = processor.claim(approval=APPROVED, owner="worker", now=100)
        assert claim is not None
        reply = _reply(claim)
        for bad in (
            replace(reply, revision_sha256="0" * 64),
            replace(reply, quick_json="x" * 4097),
        ):
            with pytest.raises(ValueError, match="invalid or stale"):
                processor.process(approval=APPROVED, claim=claim, reply=bad, now=101)
        assert not processor.receipts(approval=APPROVED)
        processor.process(approval=APPROVED, claim=claim, reply=reply, now=102)


def test_receipt_integrity_corruption_is_not_exposed(sidecar):
    _seed(sidecar, QUOTE)
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        claim = processor.claim(approval=APPROVED, owner="worker", now=100)
        assert claim is not None
        processor.process(approval=APPROVED, claim=claim, reply=_reply(claim), now=101)
    with closing(sqlite3.connect(sidecar)) as db, db:
        db.execute("UPDATE telegram_processing SET outcome_json='{}'")
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        with pytest.raises(ValueError, match="receipt integrity"):
            processor.receipts(approval=APPROVED)
        with pytest.raises(ValueError, match="receipt integrity"):
            processor.process(approval=APPROVED, claim=claim, reply=_reply(claim), now=102)


def test_capacity_and_invalid_limits_fail_without_partial_receipt(sidecar, monkeypatch):
    _seed(sidecar, QUOTE)
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        for args in ({"owner": "bad owner"}, {"lease_seconds": 0}, {"lease_seconds": 1801}):
            with pytest.raises(ValueError):
                processor.claim(approval=APPROVED, now=100, **({"owner": "worker"} | args))
        with pytest.raises(ValueError, match="receipt read limit"):
            processor.receipts(approval=APPROVED, limit=101)
        claim = processor.claim(approval=APPROVED, owner="worker", now=100)
        assert claim is not None
        with monkeypatch.context() as limited:
            limited.setattr(telegram_processing, "MAX_RECEIPT_STORAGE_BYTES", 1)
            with pytest.raises(ValueError, match="storage capacity"):
                processor.process(approval=APPROVED, claim=claim, reply=_reply(claim), now=101)
            assert not processor.receipts(approval=APPROVED)
        receipt = processor.process(approval=APPROVED, claim=claim, reply=_reply(claim), now=102)
        assert processor.receipts(approval=APPROVED) == (receipt,)


def test_revocation_during_validation_is_checked_again_at_commit(sidecar, monkeypatch):
    _seed(sidecar, QUOTE)
    original = telegram_processing._preview
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        claim = processor.claim(approval=APPROVED, owner="worker", now=100)
        assert claim is not None

        def revoke_during_preview(source, reply):
            result = original(source, reply)
            intake.fence_source(revoked=replace(APPROVED, allow_offline_text=False))
            return result

        monkeypatch.setattr(telegram_processing, "_preview", revoke_during_preview)
        with pytest.raises(ValueError, match="source is fenced"):
            processor.process(approval=APPROVED, claim=claim, reply=_reply(claim), now=101)
        row = intake._db.execute(
            "SELECT state,lease_until,receipt_sha256 FROM telegram_processing"
        ).fetchone()
        assert tuple(row) == ("blocked", None, None)


def test_incomplete_v1_schema_is_rejected_without_rewriting_file(sidecar):
    with closing(sqlite3.connect(sidecar)) as db, db:
        db.execute(telegram_intake._SCHEMA[0])
        db.execute(f"PRAGMA application_id={telegram_intake._APPLICATION_ID}")
        db.execute("PRAGMA user_version=1")
    sidecar.chmod(0o600)
    before = hashlib.sha256(sidecar.read_bytes()).hexdigest()
    with (
        pytest.raises(ValueError, match="unsupported Telegram intake"),
        TelegramIntakeStore(sidecar),
    ):
        pytest.fail("incomplete v1 sidecar must not be migrated")
    assert hashlib.sha256(sidecar.read_bytes()).hexdigest() == before
