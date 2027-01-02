"""R32: bounded readers must allow subsequent Telegram message pages."""

import json
from dataclasses import replace

import pytest

from knowledge_factory.ingest.telegram_intake import ApprovedTelegramSource, TelegramIntakeStore
from knowledge_factory.pipeline.telegram_processing import TelegramTextProcessor
from knowledge_factory.pipeline.telegram_text_preview import ScriptedTextReply, preview_ready_texts

APPROVED = ApprovedTelegramSource(987654321, "DemoNews", "fixture-r32", True)


def _source(message_id, text):
    return {"id": message_id, "type": "message", "date_unixtime": "1798761600", "text": text}


def _export(*messages):
    return json.dumps(
        {"id": APPROVED.channel_id, "type": "public_channel", "messages": messages}
    ).encode()


def _reply(source):
    return ScriptedTextReply(
        source.revision_sha256,
        json.dumps(
            {
                "annotation": "Review the public note.",
                "domain": "other",
                "tags": ["verification"],
                "relevance": 3,
                "quality": "medium",
            }
        ),
        '{"mechanisms":[]}',
    )


@pytest.fixture
def sidecar(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "telegram.sqlite3"
    with TelegramIntakeStore(path) as intake:
        intake.import_public_export(
            _export(
                _source(20, "Later independent public note."),
                _source(2, "First independent public note."),
                _source(7, "Conflicting public note."),
                _source(9, "Second independent public note."),
            ),
            approval=APPROVED,
        )
        intake.import_public_export(
            _export(_source(7, "A different revision.")), approval=APPROVED
        )
    return path


def test_ready_pages_reach_sparse_tail_and_skip_conflicted_source(sidecar):
    with TelegramIntakeStore(sidecar) as intake:
        before = intake._db.total_changes
        first = intake.ready_sources(approval=APPROVED, limit=1)
        second = intake.ready_sources(approval=APPROVED, limit=1, after_message_id=2)
        third = intake.ready_sources(approval=APPROVED, limit=1, after_message_id=9)
        assert [x.identity.provider_id for x in (*first, *second, *third)] == [
            "987654321:2",
            "987654321:9",
            "987654321:20",
        ]
        assert intake.ready_sources(approval=APPROVED, limit=1, after_message_id=20) == ()
        assert intake._db.total_changes == before


def test_preview_validates_reply_against_actual_later_page(sidecar):
    with TelegramIntakeStore(sidecar) as intake:
        tail = intake.ready_sources(approval=APPROVED, limit=3)[2]
        replies = {tail.identity.stable_key: _reply(tail)}
        result = preview_ready_texts(
            intake, approval=APPROVED, replies=replies, limit=1, after_message_id=9
        )
        assert len(result) == 1
        assert result[0].source == tail.identity
        assert result[0].status == "no_mechanism"


def test_settled_receipt_pages_survive_reopen(sidecar):
    expected = []
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        for now in range(100, 103):
            claim = processor.claim(approval=APPROVED, owner="review", now=now)
            assert claim is not None
            expected.append(
                processor.process(approval=APPROVED, claim=claim, reply=_reply(claim.source), now=now)
            )
        assert processor.claim(approval=APPROVED, owner="review", now=103) is None
    with TelegramIntakeStore(sidecar) as intake:
        processor = TelegramTextProcessor(intake)
        before = intake._db.total_changes
        page = processor.receipt_sources(approval=APPROVED, limit=1, after_message_id=2)
        assert len(page) == 1
        assert page[0][0].identity.provider_id == "987654321:9"
        assert page[0][1] == expected[1]
        assert processor.receipts(
            approval=APPROVED, limit=1, after_message_id=9
        ) == (expected[2],)
        assert processor.receipts(approval=APPROVED, after_message_id=20) == ()
        assert intake._db.total_changes == before


@pytest.mark.parametrize("cursor", [True, -1, 1.5, 2**63, "2", None])
def test_invalid_cursor_rejected(sidecar, cursor):
    with TelegramIntakeStore(sidecar) as intake:
        with pytest.raises(ValueError, match="message cursor"):
            intake.ready_sources(approval=APPROVED, after_message_id=cursor)
        processor = TelegramTextProcessor(intake)
        with pytest.raises(ValueError, match="message cursor"):
            processor.receipts(approval=APPROVED, after_message_id=cursor)


def test_later_page_does_not_bypass_authorization(sidecar):
    with TelegramIntakeStore(sidecar) as intake:
        intake.fence_source(revoked=replace(APPROVED, allow_offline_text=False))
        with pytest.raises(ValueError, match="source is fenced"):
            intake.ready_sources(approval=APPROVED, after_message_id=2)
        processor = TelegramTextProcessor(intake)
        with pytest.raises(ValueError, match="source is fenced"):
            processor.receipts(approval=APPROVED, after_message_id=2)
