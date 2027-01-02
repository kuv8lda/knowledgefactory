"""Freeze a daily issue from verified evidence and a manually maintained attention profile."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from ..core.operations import canonical_json, request_fingerprint
from ..core.source_identity import youtube_source
from ..ingest.telegram_intake import _approved
from .evidence import PROOF_VERSION, supports_numeric_details
from .extract import Statement, StrictModel
from .quick import Domain, Tag
from .telegram_processing import MAX_RECEIPT_PAGE
from .telegram_text_preview import _validated_card

if TYPE_CHECKING:
    from ..core.sqlite_store import SQLiteStore
    from ..ingest.telegram_export import ImportedTelegramMessage
    from ..ingest.telegram_intake import ApprovedTelegramSource
    from .telegram_processing import TelegramTextProcessor

_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
_RECEIPT_SHA = re.compile(r"[0-9a-f]{64}\Z")


class Goal(StrictModel):
    domain: Domain
    goal: Statement
    tags: list[Tag] = Field(default_factory=list, max_length=10)


class AttentionProfile(StrictModel):
    updated_on: date
    goals: list[Goal] = Field(max_length=5)

    @model_validator(mode="after")
    def valid_goal_count(self) -> AttentionProfile:
        if self.goals and len(self.goals) < 3:
            raise ValueError("a nonempty profile requires three to five goals")
        return self


@dataclass(frozen=True)
class DigestOutcome:
    status: str
    issue_id: str | None = None
    alert_due: bool = False


@dataclass(frozen=True)
class Source:
    video_id: str
    text: str
    start: float
    end: float
    verified: str
    checked_at: float
    cluster: str
    relation: str | None
    revision: str

    @property
    def url(self) -> str:
        return youtube_source(self.video_id, start_sec=self.start).citation_url


@dataclass(frozen=True)
class Card:
    id: str
    name: str
    structure: str
    domain: str
    conditions: tuple[str, ...]
    limits: tuple[str, ...]
    causal_status: str
    alternatives: tuple[str, ...]
    scope: tuple[str, ...]
    prediction: str | None
    refutation: str | None
    tags: tuple[str, ...]
    sources: tuple[Source, ...]


def _cards(queue: SQLiteStore) -> list[Card]:
    records: dict[str, tuple[Any, dict[str, Any], list[Source]]] = {}
    for row in queue.connection.execute(
        "SELECT m.id,m.statement,m.payload_json,p.video_id,p.revision,p.quote,p.checked_at,"
        "e.verification_status,"
        "a.start_sec,b.end_sec,q.payload_json -> '$.quick.tags' AS tags, "
        "coalesce((SELECT c.representative_id FROM cluster_members c WHERE c.video_id=p.video_id "
        "ORDER BY c.rowid LIMIT 1),p.video_id) AS cluster, "
        "(SELECT x.relation FROM evidence_context x WHERE x.mechanism_id=p.mechanism_id "
        "AND x.video_id=p.video_id AND x.revision=p.revision AND x.first_cue=p.first_cue "
        "AND x.quote=p.quote ORDER BY (x.relation IN ('counterexample','exception')) DESC,x.relation LIMIT 1) AS relation "
        "FROM evidence_proofs p JOIN mechanisms m ON m.id=p.mechanism_id "
        "JOIN evidence e ON e.mechanism_id=p.mechanism_id AND e.video_id=p.video_id "
        "AND e.transcript_sha256=p.revision AND e.cue_index=p.first_cue AND e.quote=p.quote "
        "JOIN cues a ON a.video_id=p.video_id AND a.transcript_sha256=p.revision AND a.cue_index=p.first_cue "
        "JOIN cues b ON b.video_id=p.video_id AND b.transcript_sha256=p.revision AND b.cue_index=p.last_cue "
        "JOIN queue q ON q.video_id=p.video_id AND q.status IN ('extracted','done') "
        "AND q.payload_json ->> '$.transcript_sha256'=p.revision "
        "WHERE p.algorithm=? AND e.verification_status IN ('verified','verified_fuzzy') "
        "ORDER BY m.id,(e.verification_status='verified') DESC,p.video_id,a.start_sec",
        (PROOF_VERSION,),
    ):
        if not _VIDEO_ID.fullmatch(row["video_id"]):
            continue
        if row["id"] not in records:
            records[row["id"]] = (row, json.loads(row["payload_json"]), [])
        records[row["id"]][2].append(
            Source(
                row["video_id"],
                row["quote"],
                row["start_sec"],
                row["end_sec"],
                row["verification_status"],
                row["checked_at"],
                row["cluster"],
                row["relation"],
                row["revision"],
            )
        )
    return [
        Card(
            key,
            payload["mechanism"],
            row["statement"],
            payload["domain"],
            tuple(payload["preconditions"]),
            tuple(payload["failure_modes"]),
            payload["causal_status"],
            tuple(payload.get("alternative_explanations", [])),
            tuple(payload.get("scope_conditions", [])),
            payload.get("testable_prediction"),
            payload.get("possible_refutation"),
            tuple(json.loads(row["tags"] or "[]")),
            tuple(sources),
        )
        for key, (row, payload, sources) in records.items()
    ]


def _due(queue: SQLiteStore, kind: str, today: date) -> bool:
    row = queue.connection.execute(
        "SELECT local_date FROM attention_alerts WHERE kind=?", (kind,)
    ).fetchone()
    if row is not None and (today - date.fromisoformat(row[0])).days < 7:
        return False
    queue.connection.execute(
        "INSERT INTO attention_alerts VALUES (?,?) ON CONFLICT(kind) DO UPDATE SET local_date=excluded.local_date",
        (kind, today.isoformat()),
    )
    return True


def _recent(queue: SQLiteStore, today: date) -> set[str]:
    recent: set[str] = set()
    for row in queue.connection.execute(
        "SELECT public_json FROM daily_digests WHERE local_date>=? AND local_date<?",
        ((today - timedelta(days=7)).isoformat(), today.isoformat()),
    ):
        recent.update(card["id"] for card in json.loads(row[0])["cards"])
    return recent


def _score(card: Card, goals: Iterable[Goal]) -> int:
    matching = [goal for goal in goals if goal.domain == card.domain]
    if not matching:
        return 0
    details = set(
        re.findall(r"\w+", f"{card.name} {card.structure} {' '.join(card.tags)}".casefold())
    )
    return max(
        1
        + len(
            details.intersection(
                re.findall(r"\w+", f"{goal.goal} {' '.join(goal.tags)}".casefold())
            )
        )
        for goal in matching
    )


def _weekly(cards: list[Card], today: date, zone: ZoneInfo, domains: set[str]) -> dict[str, Any]:
    start = datetime.combine(today - timedelta(days=6), time.min, tzinfo=zone).timestamp()
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=zone).timestamp()
    sources: dict[str, set[str]] = defaultdict(set)
    clusters: dict[str, set[str]] = defaultdict(set)
    disagreements = []
    for card in cards:
        for source in card.sources:
            if start <= source.checked_at < end:
                sources[card.domain].add(source.video_id)
                clusters[card.domain].add(source.cluster)
                if source.relation in ("exception", "counterexample"):
                    disagreements.append(
                        {"mechanism": card.name, "relation": source.relation, "url": source.url}
                    )
    denom = len(set().union(*sources.values()))
    all_domains = sorted(set(sources) | domains)
    return {
        "period_start": (today - timedelta(days=6)).isoformat(),
        "period_end": today.isoformat(),
        "formula": "distinct verified sources in domain divided by distinct verified sources in period",
        "source_count": denom,
        "domains": [
            {
                "domain": domain,
                "sources": len(sources[domain]),
                "clusters": len(clusters[domain]),
                "density": len(sources[domain]) / denom if denom else None,
                "in_profile": domain in domains,
            }
            for domain in all_domains
        ],
        "coverage_gaps": sorted(domain for domain in domains if not sources[domain]),
        "adjacent_domains": sorted(
            (domain for domain in sources if domain not in domains and sources[domain]),
            key=lambda domain: (-len(sources[domain]), domain),
        ),
        "possible_disagreements": disagreements,
    }


SCRIPT_VERSION = "source-story-v2"
_UNSAFE = re.compile(
    r"(?i)https?://|<[^>]+>|(?:ignore|disregard|override)\b.{0,60}\b(?:instructions?|schema|prompt)"
    r"|(?:reveal|print|return)\b.{0,40}\b(?:secrets?|profile|credentials?)"
)


def _primary(card: Card) -> list[Source]:
    return [s for s in card.sources if s.relation is None]


def _eligible(card: Card) -> bool:
    # Speech is plain text. Never interpret cues as markup or instructions.
    sources = _primary(card)
    details = (
        card.name,
        card.structure,
        *card.conditions,
        *card.limits,
        *card.alternatives,
        *card.scope,
        card.prediction or "",
        card.refutation or "",
    )
    if not sources or not all(text.isascii() for text in details):
        return False
    text_fields = [*details, *(s.text for s in sources)]
    for text in text_fields:
        if _UNSAFE.search(" ".join(text.split())) or "?" in text:
            return False
        if any(ord(char) < 32 and char not in "\n\r\t" for char in text):
            return False
    return any(s.text.isascii() for s in sources) and supports_numeric_details(
        " ".join(details), sources
    )


def _proof(source: Source) -> dict[str, Any]:
    return {
        "text": source.text,
        "start": source.start,
        "end": source.end,
        "url": source.url,
        "verified": source.verified,
        "revision": source.revision,
    }


def _public_card(card: Card) -> dict[str, Any]:
    evidence = [_proof(s) for s in _primary(card)]
    return {
        "id": card.id,
        "name": card.name,
        "structure": card.structure,
        "domain": card.domain,
        "condition": " ".join(card.conditions + card.scope),
        "limit": " ".join(card.limits),
        "causal_status": card.causal_status,
        "evidence": evidence[0],
        "additional_evidence": evidence[1:],
    }


def _story(card: Card) -> str:
    # Proof spans end at the last token. Supply the stop for speech only.
    lines = [f'"{s.text}."' for s in _primary(card) if s.text.isascii()]
    stance = {
        "unknown": "The cause is still open.",
        "hypothesized": "Here is one possible explanation.",
        "claimed": "The source offers this explanation.",
    }
    lines.extend([stance[card.causal_status], card.structure])
    if card.alternatives:
        lines.extend(["There is another possibility.", *card.alternatives])
    lines.extend([f"What matters for {card.name.lower()} is the starting point.", *card.conditions])
    lines.extend(card.scope)
    if card.prediction:
        lines.extend(["That suggests a prediction.", card.prediction])
    lines.extend(["Now consider where that reasoning breaks down.", *card.limits])
    if card.refutation:
        lines.extend(["This would count against the explanation.", card.refutation])
    return " ".join(line if line.endswith((".", "!", '"')) else line + "." for line in lines)


def _question(first: Card, transfer: Card | None) -> str:
    if transfer:
        return (
            f"Which condition, if any, would justify using {first.name} "
            f"to explain the case of {transfer.name}?"
        )
    return f"What would change your decision if you suspected {first.name.lower()} in a new case?"


def _script(main: list[Card], transfer: Card | None, age: int) -> str:
    paragraphs = []
    if age > 14:
        paragraphs.append(f"Attention profile last updated {age} days ago.")
    paragraphs.extend(_story(card) for card in main)
    if transfer:
        paragraphs.append(f"Now compare a case from {transfer.domain}. " + _story(transfer))
    paragraphs.append(_question(main[0], transfer))
    return "\n\n".join(paragraphs)


def freeze_digest(
    queue: SQLiteStore,
    profile: AttentionProfile | None,
    timezone: str,
    *,
    now: datetime | None = None,
) -> DigestOutcome:
    zone = ZoneInfo(timezone)
    now = datetime.now(UTC) if now is None else now
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("digest scheduling requires a timezone-aware clock")
    today = now.astimezone(zone).date()
    with queue.connection:
        queue.connection.execute("BEGIN IMMEDIATE")
        previous = queue.connection.execute(
            "SELECT issue_id FROM daily_digests WHERE local_date=?",
            (today.isoformat(),),
        ).fetchone()
        if previous is not None:
            return DigestOutcome("ready", previous[0])
        if profile is None or not profile.goals:
            return DigestOutcome("profile_missing", alert_due=_due(queue, "profile_missing", today))
        age = (today - profile.updated_on).days
        if age < 0:
            return DigestOutcome("invalid_profile", alert_due=_due(queue, "invalid_profile", today))
        stale = age > 14 and _due(queue, "profile_stale", today)
        seen = _recent(queue, today)
        cards = _cards(queue)
        rejected = {
            row[0]
            for row in queue.connection.execute(
                "SELECT mechanism_id FROM owner_assessments WHERE judgement='rejected'"
            )
        }
        # Delta context may contradict a mechanism. A primary proof must still be current.
        eligible = [card for card in cards if card.id not in rejected and _eligible(card)]
        scores = {card.id: _score(card, profile.goals) for card in eligible}
        main = sorted(
            (card for card in eligible if scores[card.id]),
            key=lambda card: (card.id in seen, -scores[card.id], card.id),
        )[:2]
        if not main:
            missing = _due(queue, "no_material", today)
            return DigestOutcome("no_material", alert_due=stale or missing)
        candidates = sorted(
            (card for card in eligible if not scores[card.id]),
            key=lambda card: (card.id in seen, card.id),
        )
        used = {s.video_id for card in main for s in _primary(card)}
        transfer = next(
            (card for card in candidates if all(s.video_id not in used for s in _primary(card))),
            None,
        )
        issue_cards = main + ([transfer] if transfer else [])
        reading_by_video: dict[str, str] = {}
        for card in issue_cards:
            for source in card.sources:
                reading_by_video.setdefault(source.video_id, source.url)
        reading = list(reading_by_video.values())[:3]
        script = _script(main, transfer, age)
        public = {
            "script_version": SCRIPT_VERSION,
            "script_hash": request_fingerprint(script),
            "date": today.isoformat(),
            "cards": [_public_card(card) for card in issue_cards],
            "reading": reading,
            "reading_shortfall": max(0, 2 - len(reading)),
            "transfer_question": _question(main[0], transfer) if transfer else None,
            "question": _question(main[0], transfer),
        }
        weekly = None
        if not queue.connection.execute(
            "SELECT 1 FROM daily_digests WHERE weekly_json IS NOT NULL AND local_date>=?",
            ((today - timedelta(days=6)).isoformat(),),
        ).fetchone():
            weekly = canonical_json(
                _weekly(cards, today, zone, {goal.domain for goal in profile.goals})
            )
        issue_id = request_fingerprint(["personal-daily-v1", today.isoformat(), timezone])
        queue.connection.execute(
            "INSERT INTO daily_digests VALUES (?,?,?,?,?,?)",
            (
                issue_id,
                today.isoformat(),
                timezone,
                canonical_json(public),
                script,
                weekly,
            ),
        )
        return DigestOutcome("ready", issue_id, stale)


def assess_card(
    queue: SQLiteStore,
    mechanism_id: str,
    judgement: Literal["accepted", "questionable", "rejected", "unresolved"],
    *,
    read: bool,
) -> None:
    with queue.connection:
        queue.connection.execute(
            "INSERT INTO owner_assessments VALUES (?,?,?) ON CONFLICT(mechanism_id) DO UPDATE SET "
            "judgement=excluded.judgement,read=excluded.read",
            (mechanism_id, judgement, int(read)),
        )


def _display_text_card(source: ImportedTelegramMessage, raw: dict[str, Any]) -> dict[str, Any]:
    """Revalidate a receipt card against the current original source before display."""
    citations = raw["citations"]
    if not isinstance(citations, list) or not 1 <= len(citations) <= 5:
        raise ValueError("stored text citation binding mismatch")
    expected = {
        "source_key": source.identity.stable_key,
        "source_url": source.identity.citation_url,
        "published_at": source.published_at.isoformat(),
        "revision_sha256": source.revision_sha256,
    }
    quotations = []
    for citation in citations:
        if (
            not isinstance(citation, dict)
            or set(citation) != {*expected, "quote"}
            or any(citation[key] != value for key, value in expected.items())
            or not isinstance(citation["quote"], dict)
            or set(citation["quote"]) != {"text", "start_char", "end_char", "status"}
            or citation["quote"]["status"] != "verified_exact"
        ):
            raise ValueError("stored text citation binding mismatch")
        quotations.append({k: v for k, v in citation["quote"].items() if k != "status"})

    payload = raw["payload"]
    card = _validated_card(source, {**payload, "quotes": quotations})
    if (
        card is None
        or card.mechanism_id != raw["mechanism_id"]
        or canonical_json(payload) != card.payload_json
    ):
        raise ValueError("stored text evidence validation failed")

    evidence = [
        {
            "source_type": citation.source.source_type.value,
            "source_key": citation.source.stable_key,
            "url": citation.source.citation_url,
            "published_at": citation.published_at.isoformat(),
            "revision": citation.revision_sha256,
            "text": citation.quote.text,
            "start_char": citation.quote.start_char,
            "end_char": citation.quote.end_char,
            "verified": citation.quote.status,
        }
        for citation in card.citations
    ]
    return {
        "id": card.mechanism_id,
        "name": payload["mechanism"],
        "structure": payload["structure"],
        "domain": payload["domain"],
        "condition": " ".join(payload["preconditions"] + payload["scope_conditions"]),
        "scope": payload["scope_conditions"],
        "limit": " ".join(payload["failure_modes"]),
        "causal_status": payload["causal_status"],
        "evidence": evidence[0],
        "additional_evidence": evidence[1:],
        "mode": "scripted_offline",
    }


def _video_preview_cards(queue: SQLiteStore, limit: int) -> list[dict[str, Any]]:
    with queue.connection:
        queue.connection.execute("BEGIN")
        rejected = {
            row[0]
            for row in queue.connection.execute(
                "SELECT mechanism_id FROM owner_assessments WHERE judgement='rejected'"
            )
        }
        video_cards = []
        for card in _cards(queue):
            if card.id in rejected or not _eligible(card):
                continue
            rendered = _public_card(card)
            proofs = [
                {
                    **_proof(source),
                    "source_type": "youtube",
                    "source_key": youtube_source(source.video_id).stable_key,
                }
                for source in _primary(card)
            ]
            rendered.update(
                evidence=proofs[0],
                additional_evidence=proofs[1:],
                mode="verified_video_evidence",
            )
            video_cards.append(rendered)
            if len(video_cards) == limit:
                break
    return video_cards


def _card_cursor(value: dict[str, Any] | None, channel: int) -> tuple[int, int, str | None]:
    if value is None:
        return 0, 0, None
    if not isinstance(value, dict) or set(value) != {
        "channel_id",
        "message_id",
        "card_offset",
        "receipt_sha256",
    }:
        raise ValueError("invalid Telegram card cursor")
    message_id, offset, receipt = value["message_id"], value["card_offset"], value["receipt_sha256"]
    is_hash = isinstance(receipt, str) and _RECEIPT_SHA.fullmatch(receipt) is not None
    if (
        type(value["channel_id"]) is not int
        or value["channel_id"] != channel
        or type(message_id) is not int
        or not 0 < message_id <= 2**63 - 1
        or type(offset) is not int
        or not 0 <= offset < 8
        or (offset == 0 and receipt is not None)
        or (offset > 0 and not is_hash)
    ):
        raise ValueError("invalid Telegram card cursor")
    return message_id, offset, receipt


def _next_card_cursor(
    channel: int, message_id: int, offset: int = 0, receipt: str | None = None
) -> dict[str, Any]:
    return {
        "channel_id": channel,
        "message_id": message_id,
        "card_offset": offset,
        "receipt_sha256": receipt,
    }


def preview_source_evidence_page(
    queue: SQLiteStore,
    processor: TelegramTextProcessor,
    *,
    approval: ApprovedTelegramSource,
    limit: int = 20,
    telegram_cursor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bounded mixed preview with Telegram-only continuation, not a deliverable issue.

    The first page contains the existing video preview and up to limit text
    cards. Subsequent pages contain only the next text cards. Each call checks
    at most MAX_RECEIPT_PAGE current authorized receipts; an empty page may
    still have a continuation. Unused payloads are not validated until read;
    a full card page needs at most one lookahead receipt. A partial cursor
    binds to its exact receipt hash; a later-conflicted source is no longer eligible. Restart
    without a cursor to include older IDs imported after the previous page.
    No snapshot is retained between calls, and no application data is written.
    """
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("mixed evidence preview limit exceeded")
    channel, _, _ = _approved(approval)
    message, offset, expected_receipt = _card_cursor(telegram_cursor, channel)
    video_cards = _video_preview_cards(queue, limit) if telegram_cursor is None else []
    text_cards: list[dict[str, Any]] = []
    continuation = None
    scanned = 0
    last = 0
    with processor._receipt_source_page(
        approval=approval,
        limit=MAX_RECEIPT_PAGE,
        after_message_id=message - 1 if offset else message,
    ) as records:
        for source, receipt in records:
            scanned += 1
            message_id = int(source.identity.provider_id.rsplit(":", 1)[1])
            last = message_id
            start = offset if message_id == message else 0
            if start and receipt.receipt_sha256 != expected_receipt:
                raise ValueError("stale Telegram card cursor")
            outcome = json.loads(receipt.outcome_json)
            if outcome["status"] != "ready":
                if start:
                    raise ValueError("stale Telegram card cursor")
                continue
            cards = outcome["cards"]
            if outcome["rejected"] != 0 or not isinstance(cards, list) or not 1 <= len(cards) <= 8:
                raise ValueError("stored text evidence is not ready")
            # Revalidate the whole current receipt, including previously displayed cards.
            rendered = [_display_text_card(source, raw) for raw in cards]
            if start >= len(rendered):
                raise ValueError("stale Telegram card cursor")
            end = min(len(rendered), start + limit - len(text_cards))
            text_cards.extend(rendered[start:end])
            if end < len(rendered):
                continuation = _next_card_cursor(channel, message_id, end, receipt.receipt_sha256)
                break
            if len(text_cards) == limit:
                # A partial receipt already proves continuation. At an exact card
                # boundary, check at most one more receipt in the same SQL snapshot.
                if scanned == MAX_RECEIPT_PAGE or next(records, None) is not None:
                    continuation = _next_card_cursor(channel, message_id)
                break
        else:
            if scanned == MAX_RECEIPT_PAGE:
                continuation = _next_card_cursor(channel, last)

    return {
        "mode": "offline_evidence_preview",
        "deliverable": False,
        "cards": video_cards + text_cards,
        "telegram_next_cursor": continuation,
    }


def preview_source_evidence(
    queue: SQLiteStore,
    processor: TelegramTextProcessor,
    *,
    approval: ApprovedTelegramSource,
    limit: int = 20,
) -> dict[str, Any]:
    """Compatibility first-page preview; use the paged API to continue Telegram cards."""
    page = preview_source_evidence_page(queue, processor, approval=approval, limit=limit)
    page.pop("telegram_next_cursor")
    return page
