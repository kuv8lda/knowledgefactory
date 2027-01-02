"""Durable scripted text processing on the existing Telegram intake sidecar.

A lease and a receipt fence local, deterministic R27 preview validation.
They are not provider receipts, payment authorization or an alternative budget
ledger. No transport is injected and no external submission is made.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from ..core.operations import canonical_json, request_fingerprint
from ..ingest.telegram_export import ImportedTelegramMessage
from ..ingest.telegram_intake import (
    ApprovedTelegramSource,
    TelegramIntakeStore,
    _approved,
    _read_cursor,
    _ready_record,
)
from .telegram_text_preview import (
    MAX_EXTRACT_JSON_BYTES,
    MAX_QUICK_JSON_BYTES,
    ScriptedTextReply,
    TextPreview,
    _bounded_json,
    _preview,
)

PROCESSING_VERSION = "telegram-scripted-preview-v1"
MAX_LEASE_SECONDS = 1800
MAX_RECEIPT_BYTES = 256 * 1024
MAX_RECEIPT_STORAGE_BYTES = 64 * 1024 * 1024
MAX_RECEIPT_PAGE = 100
_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class TextClaim:
    job_id: str
    owner: str
    token: int
    lease_until: float
    source: ImportedTelegramMessage


@dataclass(frozen=True)
class TextProcessingReceipt:
    job_id: str
    request_sha256: str
    receipt_sha256: str
    outcome_json: str


def _now(value: float | None) -> float:
    actual = time.time() if value is None else value
    if type(actual) not in (int, float) or not 0 <= actual <= 4_000_000_000_000:
        raise ValueError("invalid processing clock")
    return float(actual)


def _job_id(source: ImportedTelegramMessage, approval_ref: str) -> str:
    return request_fingerprint(
        [PROCESSING_VERSION, source.identity.stable_key, source.revision_sha256, approval_ref]
    )


def _receipt_hash(job: str, request_sha256: str, outcome_json: str) -> str:
    return request_fingerprint([PROCESSING_VERSION, job, request_sha256, outcome_json])


def _encode(source: ImportedTelegramMessage, preview: TextPreview) -> str:
    if preview.source != source.identity or preview.revision_sha256 != source.revision_sha256:
        raise ValueError("preview source binding mismatch")
    result = canonical_json(
        {
            "mode": "scripted_offline",
            "source_key": source.identity.stable_key,
            "source_url": source.identity.citation_url,
            "published_at": source.published_at.isoformat(),
            "revision_sha256": source.revision_sha256,
            "status": preview.status,
            "rejected": preview.rejected,
            "quick": preview.quick.model_dump(mode="json") if preview.quick is not None else None,
            "cards": [
                {
                    "mechanism_id": card.mechanism_id,
                    "payload": json.loads(card.payload_json),
                    "citations": [
                        {
                            "source_key": citation.source.stable_key,
                            "source_url": citation.source.citation_url,
                            "published_at": citation.published_at.isoformat(),
                            "revision_sha256": citation.revision_sha256,
                            "quote": asdict(citation.quote),
                        }
                        for citation in card.citations
                    ],
                }
                for card in preview.cards
            ],
        }
    )
    if not _bounded_json(result, MAX_RECEIPT_BYTES):
        raise ValueError("scripted processing receipt limit exceeded")
    return result


def _receipt(source: ImportedTelegramMessage, row: sqlite3.Row) -> TextProcessingReceipt:
    # Rows are fetched from the expected processing schema, not from an export.
    request_sha256, outcome_json = row["request_sha256"], row["outcome_json"]
    digest = row["receipt_sha256"]
    if (
        not isinstance(request_sha256, str)
        or _SHA.fullmatch(request_sha256) is None
        or not _bounded_json(outcome_json, MAX_RECEIPT_BYTES)
        or digest != _receipt_hash(row["job_id"], request_sha256, outcome_json)
        or row["job_id"] != _job_id(source, row["approval_ref"])
    ):
        raise ValueError("stored processing receipt integrity failure")
    try:
        payload = json.loads(outcome_json)
    except ValueError:
        raise ValueError("stored processing receipt integrity failure") from None
    if (
        not isinstance(payload, dict)
        or payload.get("mode") != "scripted_offline"
        or payload.get("source_key") != source.identity.stable_key
        or payload.get("source_url") != source.identity.citation_url
        or payload.get("published_at") != source.published_at.isoformat()
        or payload.get("revision_sha256") != source.revision_sha256
        or canonical_json(payload) != outcome_json
    ):
        raise ValueError("stored processing receipt integrity failure")
    return TextProcessingReceipt(row["job_id"], request_sha256, digest, outcome_json)


class TelegramTextProcessor:
    """One bounded local processing lease per approved channel, with fenced replay."""

    def __init__(self, intake: TelegramIntakeStore) -> None:
        self.intake = intake

    def claim(
        self,
        *,
        approval: ApprovedTelegramSource,
        owner: str,
        lease_seconds: int = 60,
        now: float | None = None,
    ) -> TextClaim | None:
        authority = _approved(approval)
        channel, alias, ref = authority
        stamp = _now(now)
        if not isinstance(owner, str) or _OWNER.fullmatch(owner) is None:
            raise ValueError("invalid text processing owner")
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= MAX_LEASE_SECONDS:
            raise ValueError("invalid text processing lease")
        db = self.intake._db
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not self.intake._known_source(authority):
                return None
            if db.execute(
                "SELECT 1 FROM telegram_processing WHERE channel_id=? AND state='leased' "
                "AND lease_until>? LIMIT 1",
                (channel, stamp),
            ).fetchone():
                return None
            row = db.execute(
                "SELECT m.message_id,m.published_at,r.sha256,r.text,p.job_id,p.token,p.approval_ref "
                "FROM telegram_messages m JOIN telegram_revisions r USING(channel_id,message_id) "
                "LEFT JOIN telegram_processing p ON p.channel_id=m.channel_id "
                "AND p.message_id=m.message_id AND p.revision_sha256=r.sha256 AND p.version=? "
                "WHERE m.channel_id=? AND m.state='ready' AND "
                "(SELECT COUNT(*) FROM telegram_revisions x "
                " WHERE x.channel_id=m.channel_id AND x.message_id=m.message_id)=1 "
                "AND (p.job_id IS NULL OR (p.state='leased' AND p.lease_until<=?)) "
                "ORDER BY m.message_id LIMIT 1",
                (PROCESSING_VERSION, channel, stamp),
            ).fetchone()
            if row is None:
                return None
            source = _ready_record(row, channel, alias)
            job = _job_id(source, ref)
            lease_until = stamp + lease_seconds
            if row["job_id"] is None:
                token = 1
                db.execute(
                    "INSERT INTO telegram_processing(job_id,channel_id,message_id,revision_sha256,"
                    "version,approval_ref,state,owner,token,lease_until) "
                    "VALUES (?,?,?,?,?,?,'leased',?,?,?)",
                    (
                        job,
                        channel,
                        row["message_id"],
                        source.revision_sha256,
                        PROCESSING_VERSION,
                        ref,
                        owner,
                        token,
                        lease_until,
                    ),
                )
            else:
                if row["job_id"] != job or row["approval_ref"] != ref:
                    raise ValueError("stored text processing identity mismatch")
                token = int(row["token"]) + 1
                if token >= 2**63:
                    raise ValueError("text processing token exhausted")
                db.execute(
                    "UPDATE telegram_processing SET owner=?,token=?,lease_until=? WHERE job_id=?",
                    (owner, token, lease_until, job),
                )
            return TextClaim(job, owner, token, lease_until, source)

    def _current(
        self, authority: tuple[int, str, str], claim: TextClaim, stamp: float
    ) -> tuple[ImportedTelegramMessage, sqlite3.Row]:
        channel, alias, ref = authority
        if (
            not isinstance(claim, TextClaim)
            or type(claim.token) is not int
            or claim.token < 1
            or not self.intake._known_source(authority)
        ):
            raise ValueError("text processing claim is not authorized")
        row = self.intake._db.execute(
            "SELECT p.*,m.published_at,r.sha256,r.text FROM telegram_processing p "
            "JOIN telegram_messages m USING(channel_id,message_id) "
            "JOIN telegram_revisions r ON r.channel_id=p.channel_id "
            "AND r.message_id=p.message_id AND r.sha256=p.revision_sha256 "
            "WHERE p.job_id=? AND p.channel_id=? AND p.approval_ref=? AND p.version=? "
            "AND m.state='ready' AND "
            "(SELECT COUNT(*) FROM telegram_revisions x "
            " WHERE x.channel_id=m.channel_id AND x.message_id=m.message_id)=1",
            (claim.job_id, channel, ref, PROCESSING_VERSION),
        ).fetchone()
        if (
            row is None
            or row["owner"] != claim.owner
            or row["token"] != claim.token
            or row["state"] not in ("leased", "settled")
            or (
                row["state"] == "leased"
                and (row["lease_until"] != claim.lease_until or row["lease_until"] <= stamp)
            )
        ):
            raise ValueError("lost or expired text processing claim")
        source = _ready_record(row, channel, alias)
        if source != claim.source or _job_id(source, ref) != claim.job_id:
            raise ValueError("text processing claim source mismatch")
        return source, row

    def process(
        self,
        *,
        approval: ApprovedTelegramSource,
        claim: TextClaim,
        reply: ScriptedTextReply,
        now: float | None = None,
    ) -> TextProcessingReceipt:
        """Validate one scripted reply and atomically persist at most one local receipt."""
        authority = _approved(approval)
        db = self.intake._db
        with db:
            db.execute("BEGIN")
            source, saved = self._current(authority, claim, _now(now))
            if (
                not isinstance(reply, ScriptedTextReply)
                or reply.revision_sha256 != source.revision_sha256
                or not _bounded_json(reply.quick_json, MAX_QUICK_JSON_BYTES)
                or not _bounded_json(reply.extract_json, MAX_EXTRACT_JSON_BYTES)
            ):
                raise ValueError("invalid or stale bounded scripted reply")
            request = request_fingerprint(
                [claim.job_id, reply.revision_sha256, reply.quick_json, reply.extract_json]
            )
            if saved["state"] == "settled":
                prior = _receipt(source, saved)
                if prior.request_sha256 != request:
                    raise ValueError("conflicting scripted processing replay")
                return prior  # Do not rerun even the local staged validation on exact replay.

        # Pure validation is safe to repeat after process loss; no transaction spans it.
        outcome_json = _encode(source, _preview(source, reply))
        receipt = TextProcessingReceipt(
            claim.job_id, request, _receipt_hash(claim.job_id, request, outcome_json), outcome_json
        )
        with db:
            db.execute("BEGIN IMMEDIATE")
            source, saved = self._current(authority, claim, _now(now))
            if saved["state"] == "settled":
                prior = _receipt(source, saved)
                if prior != receipt:
                    raise ValueError("conflicting scripted processing replay")
                return prior
            used_bytes = db.execute(
                "SELECT coalesce(sum(length(CAST(outcome_json AS BLOB))),0) "
                "FROM telegram_processing WHERE state='settled'"
            ).fetchone()[0]
            if used_bytes + len(outcome_json.encode("utf-8")) > MAX_RECEIPT_STORAGE_BYTES:
                raise ValueError("processing receipt storage capacity exceeded")
            db.execute(
                "UPDATE telegram_processing SET state='settled',lease_until=NULL,request_sha256=?,"
                "receipt_sha256=?,outcome_json=? WHERE job_id=?",
                (request, receipt.receipt_sha256, outcome_json, claim.job_id),
            )
        return receipt

    def receipts(
        self, *, approval: ApprovedTelegramSource, limit: int = 100, after_message_id: int = 0
    ) -> tuple[TextProcessingReceipt, ...]:
        """Only currently eligible, authorized, integrity-checked local receipts."""
        return tuple(
            receipt
            for _, receipt in self.receipt_sources(
                approval=approval, limit=limit, after_message_id=after_message_id
            )
        )

    def receipt_sources(
        self, *, approval: ApprovedTelegramSource, limit: int = 100, after_message_id: int = 0
    ) -> tuple[tuple[ImportedTelegramMessage, TextProcessingReceipt], ...]:
        """Read ordered originals and receipts in one authorization snapshot.

        Use the last source's message ID as the exclusive cursor for another
        page of the approved channel. Each page rechecks current eligibility.
        """
        with self._receipt_source_page(
            approval=approval, limit=limit, after_message_id=after_message_id
        ) as records:
            return tuple(records)

    @contextmanager
    def _receipt_source_page(
        self, *, approval: ApprovedTelegramSource, limit: int, after_message_id: int
    ) -> Iterator[Iterator[tuple[ImportedTelegramMessage, TextProcessingReceipt]]]:
        """Yield validated receipts lazily, inside one bounded authorization snapshot.

        The iterator must be consumed inside this context. Closing early avoids
        validating unused payloads and always closes the SQL cursor and read
        transaction. This is a read path, not a processing lease.
        """
        authority = _approved(approval)
        channel, alias, ref = authority
        if type(limit) is not int or not 1 <= limit <= MAX_RECEIPT_PAGE:
            raise ValueError("text processing receipt read limit exceeded")
        cursor = _read_cursor(after_message_id)
        db = self.intake._db
        with db:
            db.execute("BEGIN")
            if not self.intake._known_source(authority):
                yield iter(())
                return
            rows = db.execute(
                "SELECT p.*,m.published_at,r.sha256,r.text FROM telegram_processing p "
                "JOIN telegram_messages m USING(channel_id,message_id) "
                "JOIN telegram_revisions r ON r.channel_id=p.channel_id "
                "AND r.message_id=p.message_id AND r.sha256=p.revision_sha256 "
                "WHERE p.channel_id=? AND p.approval_ref=? AND p.version=? "
                "AND m.message_id>? AND p.state='settled' AND m.state='ready' AND "
                "(SELECT COUNT(*) FROM telegram_revisions x "
                " WHERE x.channel_id=m.channel_id AND x.message_id=m.message_id)=1 "
                "ORDER BY m.message_id LIMIT ?",
                (channel, ref, PROCESSING_VERSION, cursor, limit),
            )
            records = (
                (source, _receipt(source, row))
                for row in rows
                for source in [_ready_record(row, channel, alias)]
            )
            try:
                yield records
            finally:
                records.close()
                rows.close()
