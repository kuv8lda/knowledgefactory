"""R33: mixed evidence continues within a receipt and across bounded receipt scans."""

import json
from dataclasses import replace

import pytest
from test_digest import _facts
from test_telegram_processing_r28 import APPROVED, CHANNEL, QUOTE, _export, _reply

from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.ingest.telegram_intake import TelegramIntakeStore
from knowledge_factory.pipeline import digest
from knowledge_factory.pipeline.telegram_processing import TelegramTextProcessor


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


def _settle(stores, counts, *, ids=None):
    _, intake, processor = stores
    export = json.loads(_export(*([QUOTE] * len(counts))))
    if ids is not None:
        for record, message_id in zip(export["messages"], ids, strict=True):
            record["id"] = message_id
    intake.import_public_export(json.dumps(export).encode(), approval=APPROVED)
    receipts = []
    for index, count in enumerate(counts):
        claim = processor.claim(approval=APPROVED, owner="review", now=100 + index)
        assert claim is not None
        reply = _reply(claim)
        payload = json.loads(reply.extract_json)
        mechanism = payload["mechanisms"][0]
        if count == 0:
            payload["mechanisms"] = []
        elif count == 2:
            payload["mechanisms"].append(
                {
                    **mechanism,
                    "mechanism": "Repeated unchecked inputs",
                    "structure": "A repeated unchecked input carries its original error forward.",
                }
            )
        reply = replace(reply, extract_json=json.dumps(payload))
        receipt = processor.process(
            approval=APPROVED, claim=claim, reply=reply, now=100 + index
        )
        expected = "no_mechanism" if count == 0 else "ready"
        assert json.loads(receipt.outcome_json)["status"] == expected
        receipts.append(receipt)
    return receipts


def _text(page):
    return [card for card in page["cards"] if card["mode"] == "scripted_offline"]


def _page(stores, *, cursor=None, limit=1):
    queue, _, processor = stores
    return digest.preview_source_evidence_page(
        queue, processor, approval=APPROVED, limit=limit, telegram_cursor=cursor
    )


def test_legacy_first_page_does_not_hide_ready_receipt_behind_no_mechanism(stores):
    queue, _, processor = stores
    _settle(stores, [0, 1])
    result = digest.preview_source_evidence(queue, processor, approval=APPROVED, limit=1)
    assert set(result) == {"mode", "deliverable", "cards"}
    assert len(_text(result)) == 1
    assert _text(result)[0]["evidence"]["source_key"] == f"telegram:{CHANNEL}:2"


def test_card_cursor_resumes_same_receipt_then_next_without_repeating_video(stores, monkeypatch):
    queue, intake, _ = stores
    _facts(queue, monkeypatch, ("finance",))
    _settle(stores, [0, 2, 1])
    changes = (queue.connection.total_changes, intake._db.total_changes)
    first = _page(stores)
    assert len(first["cards"]) == 2 and len(_text(first)) == 1
    second = _page(stores, cursor=first["telegram_next_cursor"])
    assert len(second["cards"]) == len(_text(second)) == 1
    third = _page(stores, cursor=second["telegram_next_cursor"])
    assert len(third["cards"]) == len(_text(third)) == 1
    assert third["telegram_next_cursor"] is None
    cards = _text(first) + _text(second) + _text(third)
    assert [card["evidence"]["source_key"] for card in cards] == [
        f"telegram:{CHANNEL}:2",
        f"telegram:{CHANNEL}:2",
        f"telegram:{CHANNEL}:3",
    ]
    assert len({card["id"] for card in cards}) == 3
    assert all(not x["deliverable"] for x in (first, second, third))
    assert (queue.connection.total_changes, intake._db.total_changes) == changes


def test_empty_bounded_scan_has_continuation_to_later_ready_receipt(stores):
    _settle(stores, [0] * 100 + [1])
    first = _page(stores)
    assert _text(first) == []
    assert first["telegram_next_cursor"]["message_id"] == 100
    second = _page(stores, cursor=first["telegram_next_cursor"])
    assert _text(second)[0]["evidence"]["source_key"] == f"telegram:{CHANNEL}:101"
    assert second["telegram_next_cursor"] is None


def test_edit_of_partial_receipt_skips_ineligible_source(stores):
    _, intake, _ = stores
    _settle(stores, [2, 1])
    first = _page(stores)
    intake.import_public_export(_export("Edited first message."), approval=APPROVED)
    second = _page(stores, cursor=first["telegram_next_cursor"])
    assert len(_text(second)) == 1
    assert _text(second)[0]["evidence"]["source_key"] == f"telegram:{CHANNEL}:2"


def test_revocation_remains_effective_during_continuation(stores):
    _, intake, _ = stores
    _settle(stores, [2])
    cursor = _page(stores)["telegram_next_cursor"]
    intake.fence_source(revoked=replace(APPROVED, allow_offline_text=False))
    with pytest.raises(ValueError, match="source is fenced"):
        _page(stores, cursor=cursor)


def test_cursor_is_bound_to_channel_and_receipt(stores):
    _settle(stores, [2])
    cursor = _page(stores)["telegram_next_cursor"]
    with pytest.raises(ValueError, match="Telegram card cursor"):
        _page(stores, cursor={**cursor, "channel_id": CHANNEL + 1})
    with pytest.raises(ValueError, match="Telegram card cursor"):
        _page(stores, cursor={**cursor, "card_offset": True})
    with pytest.raises(ValueError, match="Telegram card cursor"):
        _page(stores, cursor={**cursor, "receipt_sha256": "0" * 64})


def test_restart_includes_older_id_inserted_after_first_page(stores):
    _settle(stores, [1, 1], ids=[5, 9])
    first = _page(stores)
    assert _text(first)[0]["evidence"]["source_key"] == f"telegram:{CHANNEL}:5"
    cursor = first["telegram_next_cursor"]
    _settle(stores, [1], ids=[3])
    continuation = _page(stores, cursor=cursor)
    assert _text(continuation)[0]["evidence"]["source_key"] == f"telegram:{CHANNEL}:9"
    restarted = _page(stores)
    assert _text(restarted)[0]["evidence"]["source_key"] == f"telegram:{CHANNEL}:3"
