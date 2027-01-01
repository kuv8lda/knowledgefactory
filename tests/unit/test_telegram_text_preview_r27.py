"""R27: real local intake-to-text-evidence path, scripted replies only."""

import hashlib
import json

import pytest

from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.ingest.telegram_intake import ApprovedTelegramSource, TelegramIntakeStore
from knowledge_factory.pipeline.digest import Source
from knowledge_factory.pipeline.evidence import Cue, verify_quote
from knowledge_factory.pipeline.extract import Mechanism
from knowledge_factory.pipeline.telegram_text_preview import ScriptedTextReply, preview_ready_texts

CHANNEL = 987654321
APPROVED = ApprovedTelegramSource(CHANNEL, "DemoNews", "fixture-r27", True)
QUOTE = "An unchecked estimate formula spreads an error to every row copying it."
STRUCTURE = "Reusing an unchecked input spreads its error through dependent work."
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
        },
        ensure_ascii=False,
    ).encode()


def _candidate(quote, start=0, *, structure=STRUCTURE, extra_quote=None):
    return {
        "mechanism": "Error propagation",
        "structure": structure,
        "domain": "other",
        "preconditions": ["Later work reuses the input"],
        "failure_modes": ["An independent check catches it"],
        "claim_type": "causal_claim",
        "causal_status": "claimed",
        "quotes": [
            {
                "text": quote,
                "start_char": start,
                "end_char": start + len(quote),
                **(extra_quote or {}),
            }
        ],
    }


def _reply(source, *cards, quick=QUICK, extract=None, revision=None):
    return ScriptedTextReply(
        revision_sha256=source.revision_sha256 if revision is None else revision,
        quick_json=quick,
        extract_json=json.dumps({"mechanisms": cards}) if extract is None else extract,
    )


@pytest.fixture
def sidecar(tmp_path):
    tmp_path.chmod(0o700)
    directory = tmp_path / "intake"
    directory.mkdir(mode=0o700)
    return directory / "telegram.sqlite3"


def test_staged_source_to_text_citations_and_reopen_without_youtube_mutation(tmp_path, sidecar):
    queue_path = tmp_path / "queue.sqlite3"
    with SQLiteStore(queue_path) as queue:
        queue.enqueue("abcdefghijk")
    before = hashlib.sha256(queue_path.read_bytes()).hexdigest()
    first_text = "Заметка: " + QUOTE
    second_text = "A different source discusses an independent check before every handoff."
    with TelegramIntakeStore(sidecar) as intake:
        intake.import_public_export(_export(first_text, second_text), approval=APPROVED)
        first, second = intake.ready_sources(approval=APPROVED)
        offset = first_text.index(QUOTE)
        replies = {
            first.identity.stable_key: _reply(first, _candidate(QUOTE, offset)),
            second.identity.stable_key: _reply(second, _candidate(QUOTE)),
        }
        original = preview_ready_texts(intake, approval=APPROVED, replies=replies)
        ready, rejected = original
        assert ready.status == "ready"
        assert ready.quick is not None and ready.quick.relevance == 3
        assert len(ready.cards) == 1
        card = ready.cards[0]
        citation = card.citations[0]
        assert citation.source.stable_key == f"telegram:{CHANNEL}:1"
        assert citation.source.citation_url == "https://t.me/demonews/1"
        assert citation.revision_sha256 == first.revision_sha256
        assert citation.published_at == first.published_at
        assert citation.quote.start_char == offset
        assert citation.quote.end_char == offset + len(QUOTE)
        assert citation.quote.text == QUOTE
        assert citation.quote.status == "verified_exact"
        assert rejected.status == "quarantined"
        assert rejected.rejected == 1 and not rejected.cards
        assert intake.status(approval=APPROVED).ready == 2
    with TelegramIntakeStore(sidecar) as intake:
        repeated = preview_ready_texts(intake, approval=APPROVED, replies=replies)
        assert repeated == original
        assert intake.status(approval=APPROVED).ready == 2
    assert hashlib.sha256(queue_path.read_bytes()).hexdigest() == before
    with SQLiteStore(queue_path) as queue:
        assert queue.status_summary()["by_status"] == {"pending": 1}
        assert queue.connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0


@pytest.mark.parametrize(
    "text,quote,structure,shift,extra",
    [
        (QUOTE, QUOTE, "The same error spreads to 777 dependent rows.", 0, {}),
        (
            "The method does not increase measured pressure under the same conditions.",
            "increase measured pressure under the same conditions.",
            STRUCTURE,
            0,
            {},
        ),
        (
            "Measurement declined by -20 mg after calibration.",
            "20 mg after calibration.",
            STRUCTURE,
            0,
            {},
        ),
        (QUOTE, QUOTE, STRUCTURE, 1, {}),
        (QUOTE, QUOTE, STRUCTURE, 0, {"timestamp": "00:00:00"}),
    ],
)
def test_exact_text_evidence_guard_rejects_bad_offsets_negation_number_or_video_time(
    sidecar, text, quote, structure, shift, extra
):
    with TelegramIntakeStore(sidecar) as intake:
        intake.import_public_export(_export(text), approval=APPROVED)
        source = intake.ready_sources(approval=APPROVED)[0]
        candidate = _candidate(
            quote, text.index(quote) + shift, structure=structure, extra_quote=extra
        )
        result = preview_ready_texts(
            intake,
            approval=APPROVED,
            replies={source.identity.stable_key: _reply(source, candidate)},
        )[0]
        assert result.status == "quarantined"
        assert result.rejected == 1
        assert not result.cards


@pytest.mark.parametrize(
    "quick,extract,status",
    [
        ("not JSON", '{"mechanisms":[]}', "rejected_quick"),
        (QUICK, '{"mechanisms":[', "rejected_extract"),
        (QUICK, '{"mechanisms":[]}', "no_mechanism"),
        ("x" * 4097, '{"mechanisms":[]}', "rejected_quick"),
    ],
)
def test_strict_quick_and_extract_envelope_bounds(sidecar, quick, extract, status):
    with TelegramIntakeStore(sidecar) as intake:
        intake.import_public_export(_export(QUOTE), approval=APPROVED)
        source = intake.ready_sources(approval=APPROVED)[0]
        result = preview_ready_texts(
            intake,
            approval=APPROVED,
            replies={source.identity.stable_key: _reply(source, quick=quick, extract=extract)},
        )[0]
        assert result.status == status
        assert not result.cards


def test_partial_candidate_failure_quarantines_all_cards(sidecar):
    with TelegramIntakeStore(sidecar) as intake:
        intake.import_public_export(_export(QUOTE), approval=APPROVED)
        source = intake.ready_sources(approval=APPROVED)[0]
        result = preview_ready_texts(
            intake,
            approval=APPROVED,
            replies={
                source.identity.stable_key: _reply(
                    source, _candidate(QUOTE), _candidate("A separate foreign text.")
                )
            },
        )[0]
        assert result.status == "quarantined"
        assert result.rejected == 1
        assert not result.cards


def test_missing_stale_and_oversize_fixtures_do_not_advance(sidecar):
    with TelegramIntakeStore(sidecar) as intake:
        intake.import_public_export(
            _export(QUOTE, "Second public message", "x" * 7001), approval=APPROVED
        )
        first, _, _ = intake.ready_sources(approval=APPROVED)
        results = preview_ready_texts(
            intake,
            approval=APPROVED,
            replies={first.identity.stable_key: _reply(first, revision="0" * 64)},
        )
        assert [result.status for result in results] == [
            "blocked_stale_fixture",
            "blocked_missing_fixture",
            "blocked_source_size",
        ]
        assert all(not result.cards for result in results)


def test_scope_conflicts_and_limit_are_checked_before_preview(sidecar):
    denied = ApprovedTelegramSource(CHANNEL, "DemoNews", "fixture-r27", False)
    with TelegramIntakeStore(sidecar) as intake:
        intake.import_public_export(_export(QUOTE), approval=APPROVED)
        source = intake.ready_sources(approval=APPROVED)[0]
        reply = _reply(source, _candidate(QUOTE))
        with pytest.raises(ValueError, match="explicit offline Telegram text approval"):
            preview_ready_texts(intake, approval=denied, replies={})
        with pytest.raises(ValueError, match="outside authorized ready page"):
            preview_ready_texts(intake, approval=APPROVED, replies={"telegram:999:1": reply})
        with pytest.raises(ValueError, match="preview limit"):
            preview_ready_texts(intake, approval=APPROVED, replies={}, limit=33)
        intake.import_public_export(_export("Edited message"), approval=APPROVED)
        with pytest.raises(ValueError, match="outside authorized ready page"):
            preview_ready_texts(
                intake, approval=APPROVED, replies={source.identity.stable_key: reply}
            )
        assert intake.status(approval=APPROVED).conflicted == 1


def test_legacy_video_schema_and_cue_citation_unchanged():
    schema = Mechanism.model_json_schema()
    legacy_fields = schema["$defs"]["Quotation"]["properties"]
    assert set(legacy_fields) == {"text", "timestamp"}
    cue = Cue(0, 13.5, 18.0, QUOTE)
    proof = verify_quote(QUOTE, "00:00:13", [cue])
    assert proof is not None and proof.start == 13.5 and proof.end == 18.0
    source = Source("abcdefghijk", "proof", 13.5, 18.0, "verified", 0, "cluster", None, "revision")
    assert source.url == "https://www.youtube.com/watch?v=abcdefghijk&t=13s"


def test_repeated_quote_requires_exact_selected_span_and_opinion_never_qualifies(sidecar):
    source_text = QUOTE + "\n" + QUOTE
    with TelegramIntakeStore(sidecar) as intake:
        intake.import_public_export(_export(source_text), approval=APPROVED)
        source = intake.ready_sources(approval=APPROVED)[0]
        second = source_text.rindex(QUOTE)
        card = _candidate(QUOTE, second)
        ready = preview_ready_texts(
            intake, approval=APPROVED, replies={source.identity.stable_key: _reply(source, card)}
        )[0]
        assert ready.status == "ready"
        assert ready.cards[0].citations[0].quote.start_char == second
        opinion = {**card, "claim_type": "opinion"}
        rejected = preview_ready_texts(
            intake, approval=APPROVED, replies={source.identity.stable_key: _reply(source, opinion)}
        )[0]
        assert rejected.status == "quarantined"
        assert not rejected.cards


def test_exact_duplicate_cards_collapse_and_conflicting_same_identity_quarantines(sidecar):
    with TelegramIntakeStore(sidecar) as intake:
        intake.import_public_export(_export(QUOTE), approval=APPROVED)
        source = intake.ready_sources(approval=APPROVED)[0]
        card = _candidate(QUOTE)
        repeated = preview_ready_texts(
            intake,
            approval=APPROVED,
            replies={source.identity.stable_key: _reply(source, card, card)},
        )[0]
        assert repeated.status == "ready"
        assert len(repeated.cards) == 1
        disagreement = {**card, "failure_modes": ["The input changes before reuse"]}
        rejected = preview_ready_texts(
            intake,
            approval=APPROVED,
            replies={source.identity.stable_key: _reply(source, card, disagreement)},
        )[0]
        assert rejected.status == "quarantined" and not rejected.cards
