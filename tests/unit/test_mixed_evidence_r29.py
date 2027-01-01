"""R29 mixed evidence display, never a frozen or deliverable issue."""

import json
from dataclasses import replace

import pytest
from test_digest import _facts
from test_telegram_processing_r28 import APPROVED, CHANNEL, QUOTE, _export, _reply

from knowledge_factory.core.operations import canonical_json
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.ingest.telegram_intake import TelegramIntakeStore
from knowledge_factory.pipeline.digest import assess_card, preview_source_evidence
from knowledge_factory.pipeline.telegram_processing import TelegramTextProcessor, _receipt_hash


@pytest.fixture
def stores(tmp_path):
    tmp_path.chmod(0o700)
    directory = tmp_path / "intake"
    directory.mkdir(mode=0o700)
    with (
        SQLiteStore(tmp_path / "queue.sqlite3") as queue,
        TelegramIntakeStore(directory / "telegram.sqlite3") as intake,
    ):
        yield queue, intake, TelegramTextProcessor(intake)


def _settle(intake, processor, *, text=QUOTE, malformed=False):
    intake.import_public_export(_export(text), approval=APPROVED)
    claim = processor.claim(approval=APPROVED, owner="review", now=100)
    assert claim is not None
    reply = _reply(claim)
    if malformed:
        reply = replace(reply, extract_json="{bad")
    else:
        payload = json.loads(reply.extract_json)
        payload["mechanisms"][0]["scope_conditions"] = ["Only copied formulas"]
        reply = replace(reply, extract_json=json.dumps(payload))
    return processor.process(approval=APPROVED, claim=claim, reply=reply, now=101)


def _preview(stores, *, approval=APPROVED, limit=20):
    queue, _, processor = stores
    return preview_source_evidence(queue, processor, approval=approval, limit=limit)


def test_mixed_actual_extract_and_scripted_receipt_preserve_distinct_proof_shapes(
    stores, monkeypatch
):
    queue, intake, processor = stores
    _facts(queue, monkeypatch, ("finance",))
    _settle(intake, processor, text=QUOTE + " Дополнительный контекст.")
    before = queue.connection.total_changes
    ledger = queue.connection.execute("SELECT * FROM operations ORDER BY operation_key").fetchall()
    result = _preview(stores)
    assert result["mode"] == "offline_evidence_preview" and result["deliverable"] is False
    video, text = result["cards"]
    vp, tp = video["evidence"], text["evidence"]
    assert video["mode"] == "verified_video_evidence"
    assert vp["source_key"] == "youtube:abcdefghijk" and vp["source_type"] == "youtube"
    assert vp["start"] == 1.5 and vp["end"] == 6 and vp["url"].endswith("&t=1s")
    assert "published_at" not in vp and "start_char" not in vp
    assert text["mode"] == "scripted_offline"
    assert text["scope"] == ["Only copied formulas"]
    assert tp["source_key"] == f"telegram:{CHANNEL}:1" and tp["source_type"] == "telegram"
    assert tp["url"] == "https://t.me/demonews/1"
    assert tp["published_at"] == "2027-01-01T00:00:00+00:00"
    assert tp["text"] == QUOTE + " Дополнительный контекст."
    assert tp["start_char"] == 0 and tp["end_char"] == len(tp["text"])
    assert "start" not in tp and "end" not in tp
    assert tp["verified"] == "verified_exact" and len(tp["revision"]) == 64
    assert APPROVED.approval_ref not in json.dumps(result)
    assert _preview(stores) == result
    assert queue.connection.total_changes == before
    after = queue.connection.execute("SELECT * FROM operations ORDER BY operation_key").fetchall()
    assert after == ledger
    assert queue.connection.execute("SELECT COUNT(*) FROM daily_digests").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["edit", "revoke"])
def test_changed_rights_or_revision_remove_text_without_touching_video(
    stores, monkeypatch, change
):
    queue, intake, processor = stores
    _facts(queue, monkeypatch, ("finance",))
    _settle(intake, processor)
    initial = _preview(stores)
    assert len(initial["cards"]) == 2
    if change == "edit":
        intake.import_public_export(_export("Edited message"), approval=APPROVED)
    else:
        intake.fence_source(revoked=replace(APPROVED, allow_offline_text=False))
        with pytest.raises(ValueError, match="source is fenced"):
            _preview(stores)
        return
    assert _preview(stores)["cards"] == initial["cards"][:1]


def test_unsettled_rejected_or_unapproved_text_not_shown(stores, monkeypatch):
    queue, intake, processor = stores
    _facts(queue, monkeypatch, ("finance",))
    _settle(intake, processor, malformed=True)
    intake.import_public_export(_export(QUOTE, "Second unprocessed source"), approval=APPROVED)
    claim = processor.claim(approval=APPROVED, owner="review", now=102)
    assert claim is not None
    video = _preview(stores)["cards"]
    assert len(video) == 1 and video[0]["evidence"]["source_type"] == "youtube"
    assess_card(queue, video[0]["id"], "rejected", read=False)
    assert _preview(stores)["cards"] == []
    with pytest.raises(ValueError):
        _preview(stores, approval=replace(APPROVED, allow_offline_text=False))


def test_nested_citation_binding_fails_closed_even_with_recomputed_receipt_hash(stores):
    _, intake, processor = stores
    receipt = _settle(intake, processor)
    outcome = json.loads(receipt.outcome_json)
    outcome["cards"][0]["citations"][0]["source_key"] = "telegram:999:1"
    altered = canonical_json(outcome)
    with intake._db:
        intake._db.execute(
            "UPDATE telegram_processing SET outcome_json=?,receipt_sha256=? WHERE job_id=?",
            (
                altered,
                _receipt_hash(receipt.job_id, receipt.request_sha256, altered),
                receipt.job_id,
            ),
        )
    with pytest.raises(ValueError, match="citation binding"):
        _preview(stores)


@pytest.mark.parametrize("limit", [0, 101, True])
def test_preview_rejects_unbounded_page(stores, limit):
    with pytest.raises(ValueError, match="preview limit"):
        _preview(stores, limit=limit)
