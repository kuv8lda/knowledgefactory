"""Bounded local Quick/Extract validation preview for staged public Telegram text.

This is a non-consuming offline path from the existing Telegram intake.
Only supplied, revision-bound scripted JSON replies are accepted. There is
no provider transport, operation ledger mutation, external delivery or
worker lease. Video Quick/Extract schemas and request identities stay intact.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import Field, ValidationError, create_model

from ..core.operations import canonical_json, request_fingerprint
from ..core.source_identity import SourceIdentity
from ..ingest.telegram_export import ImportedTelegramMessage
from ..ingest.telegram_intake import ApprovedTelegramSource, TelegramIntakeStore
from .evidence import VerifiedTextQuote, supports_numeric_details, verify_text_quote
from .extract import EXTRACT_VERSION, MAX_FRAGMENT_BYTES, Mechanism, StrictModel
from .quick import QuickAnnotation

MAX_PREVIEW_SOURCES = 32
MAX_QUICK_JSON_BYTES = 4096
MAX_EXTRACT_JSON_BYTES = 24_000
TEXT_EXTRACT_VERSION = "telegram-text-exact-v1"
PreviewStatus = Literal[
    "ready",
    "no_mechanism",
    "quarantined",
    "rejected_quick",
    "rejected_extract",
    "blocked_source_size",
    "blocked_missing_fixture",
    "blocked_stale_fixture",
]


class TextQuotation(StrictModel):
    text: str = Field(min_length=8, max_length=650)
    start_char: int = Field(ge=0)
    end_char: int = Field(gt=0)


# Inherit the actual mechanism validator, replacing only the quote schema.
# Do not alter Mechanism itself, its schema, prompt, or request fingerprint.
_TextMechanism = create_model(
    "TelegramTextMechanism",
    __base__=Mechanism,
    quotes=(list[TextQuotation], Field(min_length=1, max_length=5)),
)


class _TextExtraction(StrictModel):
    mechanisms: list[dict[str, Any]] = Field(max_length=8)


@dataclass(frozen=True)
class ScriptedTextReply:
    revision_sha256: str
    quick_json: str
    extract_json: str


@dataclass(frozen=True)
class TextCitation:
    source: SourceIdentity
    published_at: datetime
    revision_sha256: str
    quote: VerifiedTextQuote


@dataclass(frozen=True)
class TextCard:
    mechanism_id: str
    payload_json: str
    citations: tuple[TextCitation, ...]


@dataclass(frozen=True)
class TextPreview:
    source: SourceIdentity
    revision_sha256: str
    status: PreviewStatus
    quick: QuickAnnotation | None = None
    cards: tuple[TextCard, ...] = ()
    rejected: int = 0


def _bounded_json(value: str, limit: int) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return len(value.encode("utf-8")) <= limit
    except UnicodeError:
        return False


def _validated_card(source: ImportedTelegramMessage, raw: dict[str, Any]) -> TextCard | None:
    try:
        candidate = _TextMechanism.model_validate(raw)
        payload = candidate.model_dump()
        quotations = [TextQuotation.model_validate(item) for item in payload.pop("quotes")]
    except ValidationError:
        return None

    proofs = []
    for quote in quotations:
        verified = verify_text_quote(quote.text, quote.start_char, quote.end_char, source.text)
        if verified is None:
            return None
        proofs.append(verified)
    if payload["claim_type"] in ("opinion", "correlation") or any(
        not supports_numeric_details(statement, proofs)
        for statement in (
            payload["structure"],
            *payload["preconditions"],
            *payload["failure_modes"],
            *payload["alternative_explanations"],
            *payload["scope_conditions"],
            payload["testable_prediction"] or "",
            payload["possible_refutation"] or "",
        )
    ):
        return None
    mechanism_id = request_fingerprint(
        [
            source.identity.stable_key,
            source.revision_sha256,
            EXTRACT_VERSION,
            TEXT_EXTRACT_VERSION,
            payload["structure"],
        ]
    )
    return TextCard(
        mechanism_id,
        canonical_json(payload),
        tuple(
            TextCitation(source.identity, source.published_at, source.revision_sha256, proof)
            for proof in proofs
        ),
    )


def _preview(source: ImportedTelegramMessage, reply: ScriptedTextReply | None) -> TextPreview:
    key = (source.identity, source.revision_sha256)
    blob = source.text.encode("utf-8")
    if len(blob) > MAX_FRAGMENT_BYTES:
        # This one-message path never truncates or invents evidence from a larger document.
        return TextPreview(*key, "blocked_source_size")
    if hashlib.sha256(blob).hexdigest() != source.revision_sha256:
        raise ValueError("stored text revision hash mismatch")
    if reply is None:
        return TextPreview(*key, "blocked_missing_fixture")
    if not isinstance(reply, ScriptedTextReply):
        raise ValueError("offline scripted reply required")
    if reply.revision_sha256 != source.revision_sha256:
        return TextPreview(*key, "blocked_stale_fixture")
    try:
        if not _bounded_json(reply.quick_json, MAX_QUICK_JSON_BYTES):
            raise ValueError
        quick = QuickAnnotation.model_validate_json(reply.quick_json)
    except ValueError:
        return TextPreview(*key, "rejected_quick")
    try:
        if not _bounded_json(reply.extract_json, MAX_EXTRACT_JSON_BYTES):
            raise ValueError
        extraction = _TextExtraction.model_validate_json(reply.extract_json)
    except ValueError:
        return TextPreview(*key, "rejected_extract", quick)
    if not extraction.mechanisms:
        return TextPreview(*key, "no_mechanism", quick)

    cards: dict[str, TextCard] = {}
    rejected = 0
    for raw in extraction.mechanisms:
        card = _validated_card(source, raw)
        if card is None:
            rejected += 1
            continue
        previous = cards.get(card.mechanism_id)
        if previous is not None and previous != card:
            # Never silently choose between two conflicting cards for one mechanism ID.
            rejected += 1
        else:
            cards[card.mechanism_id] = card
    if rejected:
        # Do not publish even a valid sibling from a partially unresolved source.
        return TextPreview(*key, "quarantined", quick, rejected=rejected)
    return TextPreview(*key, "ready", quick, tuple(cards.values()))


def preview_ready_texts(
    intake: TelegramIntakeStore,
    *,
    approval: ApprovedTelegramSource,
    replies: dict[str, ScriptedTextReply],
    limit: int = MAX_PREVIEW_SOURCES,
    after_message_id: int = 0,
) -> tuple[TextPreview, ...]:
    """Run existing validation on one bounded authorized message-ID page."""
    if type(limit) is not int or not 1 <= limit <= MAX_PREVIEW_SOURCES:
        raise ValueError("Telegram text preview limit exceeded")
    sources = intake.ready_sources(
        approval=approval, limit=limit, after_message_id=after_message_id
    )
    keys = {source.identity.stable_key for source in sources}
    if not isinstance(replies, dict) or set(replies) - keys:
        raise ValueError("scripted reply outside authorized ready page")
    return tuple(_preview(source, replies.get(source.identity.stable_key)) for source in sources)
