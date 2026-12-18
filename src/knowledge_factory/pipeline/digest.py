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
from .evidence import PROOF_VERSION
from .extract import Statement, StrictModel
from .quick import Domain, Tag

if TYPE_CHECKING:
    from ..core.sqlite_store import SQLiteStore

_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")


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

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}&t={int(self.start)}s"


@dataclass(frozen=True)
class Card:
    id: str
    name: str
    structure: str
    domain: str
    conditions: tuple[str, ...]
    limits: tuple[str, ...]
    causal_status: str
    tags: tuple[str, ...]
    sources: tuple[Source, ...]


def _cards(queue: SQLiteStore) -> list[Card]:
    records: dict[str, tuple[Any, dict[str, Any], list[Source]]] = {}
    for row in queue.connection.execute(
        "SELECT m.id,m.statement,m.payload_json,p.video_id,p.quote,p.checked_at,e.verification_status,"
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


def _public_card(card: Card) -> dict[str, Any]:
    source = next(item for item in card.sources if item.relation is None)
    return {
        "id": card.id,
        "name": card.name,
        "structure": card.structure,
        "domain": card.domain,
        "condition": card.conditions[0],
        "limit": card.limits[0],
        "causal_status": card.causal_status,
        "evidence": {
            "text": source.text,
            "start": source.start,
            "end": source.end,
            "url": source.url,
            "verified": source.verified,
        },
    }


def _script(main: list[Card], transfer: Card | None, age: int) -> str:
    paragraphs = []
    if age > 14:
        paragraphs.append(f"Attention profile last updated {age} days ago.")
    paragraphs.append(
        "Listen for the step that connects a cause and its outcome. A label can sound familiar "
        "while concealing that connection. A useful explanation tells you what would have to "
        "happen between the two and when you would expect the outcome to change. Keep those "
        "ideas separate as you listen. When the source describes an example, ask what it "
        "actually observed and which parts of the explanation were inferred afterwards. "
        "The original words and the point where they occur are available on the reading page."
    )
    for card in main:
        paragraphs.append(
            f"Consider {card.name}. The source describes it this way. {card.structure} "
            f"Look for this condition in the account. {card.conditions[0]} A limit is {card.limits[0]} "
            "The condition tells you where to look for the proposed connection. The limit "
            "gives you a case worth checking even if the explanation initially sounds right. "
            "Picture the source's sequence of events without assuming that each later event "
            "was caused by the earlier one. Where would you need an independent observation "
            "to tell the difference? Hold that question as you consider the evidence."
        )
    paragraphs.append(
        "A quotation can settle what the source said. The strength of the explanation also "
        "depends on the observations behind it. If two accounts describe the same outcome, "
        "consider whether they have identified separate causes or are only using different names "
        "for the same intermediate step. An exception is particularly informative when the stated "
        "condition held but the outcome still changed. It may show that another condition was "
        "important or that the original account was too broad. You can leave that question open "
        "if the passage does not give enough information."
    )
    paragraphs.append(
        "When you look up the passage, start near the time shown beside the quote and continue "
        "until the author finishes the thought. Listen for qualifiers about where it happened and "
        "how the result was measured. If a qualifier changes the apparent claim, keep it attached to "
        "the example. Check whether a second source contributes a separate observation or retells "
        "the same one. That distinction changes how much you can learn from agreement between "
        "the accounts. A missing comparison is a reason to suspend a conclusion."
    )
    if transfer is not None:
        paragraphs.append(
            f"Consider a second mechanism from {transfer.domain}. {transfer.structure} "
            f"It depends on this condition. {transfer.conditions[0]} "
            "Similarity between the outcomes is a starting point for comparison. Look for "
            "the corresponding intermediate step. If one example relies on a condition that "
            "has no counterpart in the other, the analogy may only work in a narrow setting. "
            "Where would the condition behind today's main mechanism hold here, and what "
            "would make the analogy fail?"
        )
    else:
        paragraphs.append(
            "Today's verified material did not supply a cross-domain example. Compare two "
            "cases within the source's own setting. Think about changing only the condition "
            "that the author called important. In one case it holds. In the other it does not. "
            "What difference would you expect to see in the intermediate step? An outcome "
            "that stays the same across both cases could mean the condition matters less than "
            "the account suggests. It could also mean that the proposed comparison was incomplete."
        )
    paragraphs.append(
        "If it is useful and safe, write down one point where the condition may apply in ordinary "
        "work, along with a single observation that would make you change your mind. Choose a case "
        "you can recognize from your own experience. Keep the observation close enough to the "
        "proposed intermediate step that it could help distinguish two accounts of what happened. "
        "If the condition cannot be observed in your setting, leave it as a question for the source "
        "rather than making a decision from the analogy."
    )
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
        eligible = [
            card
            for card in cards
            if card.id not in rejected and any(source.relation is None for source in card.sources)
        ]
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
        transfer = candidates[0] if candidates else None
        issue_cards = main + ([transfer] if transfer else [])
        reading_by_video: dict[str, str] = {}
        for card in issue_cards:
            for source in card.sources:
                reading_by_video.setdefault(source.video_id, source.url)
        reading = list(reading_by_video.values())[:3]
        public = {
            "date": today.isoformat(),
            "cards": [_public_card(card) for card in issue_cards],
            "reading": reading,
            "reading_shortfall": max(0, 2 - len(reading)),
            "transfer_question": "Where would the same condition hold, and what would make the analogy fail?"
            if transfer
            else None,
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
                _script(main, transfer, age),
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
