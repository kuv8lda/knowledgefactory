"""R34: measure real receipt validation work for bounded mixed preview pages."""

import pytest
from test_mixed_card_cursor_r33 import _page, _settle
from test_mixed_card_cursor_r33 import stores as stores

from knowledge_factory.pipeline import telegram_processing
from knowledge_factory.pipeline.telegram_processing import TelegramTextProcessor
from test_telegram_processing_r28 import APPROVED


def _meter(monkeypatch):
    real = telegram_processing._receipt
    sizes = []

    def measured(source, row):
        sizes.append(len(row["outcome_json"].encode("utf-8")))
        return real(source, row)

    monkeypatch.setattr(telegram_processing, "_receipt", measured)
    return sizes


def _payload_bytes(receipts):
    return sum(len(receipt.outcome_json.encode("utf-8")) for receipt in receipts)


@pytest.mark.parametrize(("cards", "expected"), [(2, 1), (1, 2)])
def test_dense_preview_avoids_eager_validation_of_unused_receipts(stores, monkeypatch, cards, expected):
    _, intake, _ = stores
    receipts = _settle(stores, [cards] * 101)
    sizes = _meter(monkeypatch)
    before = intake._db.total_changes
    page = _page(stores)
    assert len(page["cards"]) == 1
    assert page["telegram_next_cursor"] is not None
    assert (len(sizes), sum(sizes)) == (expected, _payload_bytes(receipts[:expected]))
    assert intake._db.total_changes == before
    assert not intake._db.in_transaction


def test_empty_scan_still_checks_full_budget_and_reaches_late_card(stores, monkeypatch):
    _, intake, _ = stores
    receipts = _settle(stores, [0] * 100 + [1])
    sizes = _meter(monkeypatch)
    first = _page(stores)
    assert first["cards"] == []
    assert (len(sizes), sum(sizes)) == (100, _payload_bytes(receipts[:100]))
    sizes.clear()
    second = _page(stores, cursor=first["telegram_next_cursor"])
    assert len(second["cards"]) == 1
    assert second["telegram_next_cursor"] is None
    assert (len(sizes), sum(sizes)) == (1, _payload_bytes(receipts[100:]))
    assert not intake._db.in_transaction


def test_future_corrupt_receipt_fails_closed_when_read_not_on_earlier_safe_page(stores):
    _, intake, processor = stores
    receipts = _settle(stores, [1] * 4)
    with intake._db:
        intake._db.execute(
            "UPDATE telegram_processing SET receipt_sha256=? WHERE job_id=?",
            ("0" * 64, receipts[2].job_id),
        )
    first = _page(stores)
    assert len(first["cards"]) == 1
    assert not intake._db.in_transaction
    with pytest.raises(ValueError, match="stored processing receipt integrity failure"):
        _page(stores, cursor=first["telegram_next_cursor"])
    assert not intake._db.in_transaction
    assert isinstance(processor, TelegramTextProcessor)
    with pytest.raises(ValueError, match="stored processing receipt integrity failure"):
        processor.receipt_sources(approval=APPROVED)
    assert not intake._db.in_transaction
