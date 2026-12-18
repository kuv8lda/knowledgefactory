"""Persist deterministic selection waves without dropping deferred candidates."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..core.operations import canonical_json, request_fingerprint
from .quick import QUICK_VERSION, TEXT_VERSION

if TYPE_CHECKING:
    from ..core.sqlite_store import SQLiteStore

DOMAINS = ("finance", "fitness", "nutrition", "philosophy", "style", "social", "biology", "other")
WAVE_VERSION = "wave-v1"


@dataclass(frozen=True)
class WaveSummary:
    wave_id: str
    pool: int
    selected: tuple[str, ...]
    coverage: dict[str, tuple[int, int]]


def _summary(queue: SQLiteStore, wave_id: str) -> WaveSummary:
    coverage = dict.fromkeys(DOMAINS, (0, 0))
    pool = 0
    for domain, count, chosen in queue.connection.execute(
        "SELECT domain,count(*),sum(selected) FROM wave_candidates WHERE wave_id=? GROUP BY domain",
        (wave_id,),
    ):
        coverage[domain] = (count, chosen)
        pool += count
    selected = tuple(
        row[0]
        for row in queue.connection.execute(
            "SELECT video_id FROM wave_candidates WHERE wave_id=? AND selected=1 ORDER BY rank",
            (wave_id,),
        )
    )
    return WaveSummary(wave_id, pool, selected, coverage)


def freeze_wave(
    queue: SQLiteStore,
    wave_id: str,
    *,
    seed: str,
    size: int = 5000,
    priorities: Mapping[str, int] | None = None,
) -> WaveSummary:
    if not wave_id or not seed or type(size) is not int or not 1 <= size <= 5000:
        raise ValueError("a named wave and seed require a capacity between 1 and 5000")
    priorities = priorities or {}
    if any(
        key not in DOMAINS or type(value) is not int or not 1 <= value <= 100
        for key, value in priorities.items()
    ):
        raise ValueError("domain priorities must be integers between 1 and 100")
    rules = canonical_json(
        {
            "version": WAVE_VERSION,
            "size": size,
            "seed": seed,
            "priorities": dict(priorities),
            "quick_version": QUICK_VERSION,
            "text_version": TEXT_VERSION,
        }
    )
    with queue.connection:
        queue.connection.execute("BEGIN IMMEDIATE")
        current = queue.connection.execute(
            "SELECT rules_json FROM waves WHERE wave_id=?", (wave_id,)
        ).fetchone()
        if current is not None:
            if rules != current[0]:
                raise ValueError("wave already exists with different selection rules")
            return _summary(queue, wave_id)
        inserted = queue.connection.execute("INSERT INTO waves VALUES (?,?)", (wave_id, rules))
        cohorts: dict[tuple[int, str], list[tuple[str, str, int]]] = defaultdict(list)
        seen: set[str] = set()
        for row in queue.connection.execute(
            "WITH history AS ("
            " SELECT wv.text_sha256, min(w.rowid) AS cohort, max(wv.selected) AS was_selected"
            " FROM wave_candidates wv JOIN waves w USING(wave_id) GROUP BY wv.text_sha256"
            "), eligible AS ("
            " SELECT video_id, payload_json ->> '$.quick.text_sha256' AS sha,"
            " payload_json ->> '$.quick.domain' AS domain, payload_json ->> '$.quick.relevance' AS score"
            " FROM queue WHERE status IN ('quick_done','fetched_full','extracted','done')"
            " AND skip_reason IS NULL AND payload_json ->> '$.quick.version' = ?"
            " AND payload_json ->> '$.quick.text_version' = ?"
            ") SELECT eligible.*, coalesce(cohort, ?) AS cohort FROM eligible"
            " LEFT JOIN history ON text_sha256=sha WHERE coalesce(was_selected,0)=0 ORDER BY video_id",
            (QUICK_VERSION, TEXT_VERSION, inserted.lastrowid),
        ):
            if row["sha"] not in seen:
                seen.add(row["sha"])
                cohorts[row["cohort"], row["domain"]].append(
                    (row["sha"], row["video_id"], row["score"])
                )

        order = []
        for (cohort, domain), items in cohorts.items():
            items.sort(key=lambda item: (-item[2], request_fingerprint([seed, item[1]]), item[1]))
            weight = priorities.get(domain, 1)
            for index, (sha, video_id, score) in enumerate(items):
                order.append(
                    (cohort, index // weight, -weight, domain, index, sha, video_id, score)
                )
        order.sort()
        queue.connection.executemany(
            "INSERT INTO wave_candidates VALUES (?,?,?,?,?,?,?,?)",
            (
                (
                    wave_id,
                    sha,
                    video_id,
                    domain,
                    score,
                    rank,
                    "domain rotation and relevance"
                    if rank <= size
                    else "deferred to later capacity",
                    int(rank <= size),
                )
                for rank, (_, _, _, domain, _, sha, video_id, score) in enumerate(order, 1)
            ),
        )
        return _summary(queue, wave_id)
