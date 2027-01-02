"""Private, local review store; no routes, providers or shared-user authorization."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ..core.operations import canonical_json
from .agent_manifest_review import parse_agent_manifest

if TYPE_CHECKING:
    from collections.abc import Iterator

_APP_ID = 0x4B464D31
Decision = Literal["supported", "rejected"]
State = Literal["candidate", "supported", "rejected", "stale", "withdrawn"]

_SCHEMA = """
CREATE TABLE sources (
    source_key TEXT PRIMARY KEY, current_observation TEXT NOT NULL,
    current_time TEXT NOT NULL, withdrawn INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE observations (
    id TEXT PRIMARY KEY, source_key TEXT NOT NULL REFERENCES sources(source_key),
    observed_at TEXT NOT NULL, payload TEXT NOT NULL,
    UNIQUE(source_key, observed_at)
);
CREATE TABLE manifests (run_id TEXT PRIMARY KEY, digest TEXT NOT NULL, header TEXT NOT NULL);
CREATE TABLE cards (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE bindings (
    card_id TEXT NOT NULL REFERENCES cards(id),
    observation_id TEXT NOT NULL REFERENCES observations(id),
    PRIMARY KEY(card_id, observation_id)
);
CREATE TABLE manifest_cards (
    run_id TEXT NOT NULL REFERENCES manifests(run_id), position INTEGER NOT NULL,
    local_id TEXT NOT NULL, card_id TEXT NOT NULL REFERENCES cards(id),
    PRIMARY KEY(run_id, position)
);
CREATE TABLE reviews (
    id INTEGER PRIMARY KEY, card_id TEXT NOT NULL REFERENCES cards(id),
    decision TEXT NOT NULL CHECK(decision IN ('supported','rejected')),
    reviewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def _digest(payload: str) -> str:
    return hashlib.sha256(payload.encode()).hexdigest()


def _private(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    correct_kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (
        not correct_kind
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or (not directory and info.st_nlink != 1)
    ):
        raise PermissionError("reference store requires a private owner-only directory and file")


class LocalManifestStore:
    """One trusted local owner; candidate claims and declarations remain unverified.

    Pass a dedicated path inside an already private directory. No migration of
    other databases, no raw source contents, and no authority inferred from input.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        _private(path.parent, directory=True)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            with self._db():
                pass
        else:
            os.close(fd)
            _private(path, directory=False)
            with closing(sqlite3.connect(path)) as db:
                db.executescript(
                    f"BEGIN IMMEDIATE; PRAGMA application_id={_APP_ID};{_SCHEMA}COMMIT;"
                )

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        _private(self.path.parent, directory=True)
        _private(self.path, directory=False)
        with closing(sqlite3.connect(self.path)) as db:
            if db.execute("PRAGMA application_id").fetchone()[0] != _APP_ID:
                raise ValueError("not a local reference database")
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    def import_manifest(self, raw: bytes, *, reference_storage_approved: bool) -> tuple[str, ...]:
        """Import only after a trusted caller authorizes local reference retention.

        Exact run retries are idempotent. Local candidate IDs and envelope
        metadata are not part of card identity; bound observations are.
        """
        if reference_storage_approved is not True:
            raise ValueError("explicit reference-storage approval required")
        manifest = parse_agent_manifest(raw)
        digest = _digest(canonical_json(manifest.model_dump(mode="json")))
        bound: dict[str, str] = {}
        with self._db() as db:
            for source in manifest.sources:
                payload = canonical_json(source.model_dump(mode="json"))
                observation = _digest(payload)
                time = datetime.fromisoformat(source.retrieved_at[:-1] + "+00:00").isoformat(
                    timespec="seconds"
                )
                current = db.execute(
                    "SELECT current_observation, current_time, withdrawn FROM sources WHERE source_key=?",
                    (source.key,),
                ).fetchone()
                if current is None:
                    db.execute(
                        "INSERT INTO sources(source_key,current_observation,current_time) VALUES(?,?,?)",
                        (source.key, observation, time),
                    )
                elif current[2]:
                    raise ValueError("source is withdrawn")
                elif time > current[1]:
                    db.execute(
                        "UPDATE sources SET current_observation=?,current_time=? WHERE source_key=?",
                        (observation, time, source.key),
                    )
                prior = db.execute(
                    "SELECT id FROM observations WHERE source_key=? AND observed_at=?",
                    (source.key, time),
                ).fetchone()
                if prior is not None and prior[0] != observation:
                    raise ValueError("conflicting observation")
                db.execute(
                    "INSERT OR IGNORE INTO observations VALUES(?,?,?,?)",
                    (observation, source.key, time, payload),
                )
                bound[source.key] = observation

            recorded = db.execute(
                "SELECT digest FROM manifests WHERE run_id=?", (manifest.run_id,)
            ).fetchone()
            if recorded is not None:
                if recorded[0] != digest:
                    raise ValueError("conflicting run ID")
                return tuple(
                    str(row[0])
                    for row in db.execute(
                        "SELECT card_id FROM manifest_cards WHERE run_id=? ORDER BY position",
                        (manifest.run_id,),
                    )
                )
            header = canonical_json(
                manifest.model_dump(mode="json", exclude={"sources", "cards"})
            )
            db.execute("INSERT INTO manifests VALUES(?,?,?)", (manifest.run_id, digest, header))
            cards: list[str] = []
            for position, card in enumerate(manifest.cards):
                evidence = sorted(
                    canonical_json(
                        {
                            "observation_id": bound[locator.source_key],
                            "locator": locator.model_dump(mode="json"),
                        }
                    )
                    for locator in card.evidence
                )
                payload = canonical_json(
                    {
                        "kind": card.kind,
                        "statement": card.statement,
                        "subject": bound[card.subject_source_key],
                        "evidence": evidence,
                    }
                )
                card_id = _digest(payload)
                db.execute("INSERT OR IGNORE INTO cards VALUES(?,?)", (card_id, payload))
                references = {bound[card.subject_source_key]}
                references.update(bound[locator.source_key] for locator in card.evidence)
                db.executemany(
                    "INSERT OR IGNORE INTO bindings VALUES(?,?)",
                    [(card_id, version) for version in sorted(references)],
                )
                db.execute(
                    "INSERT INTO manifest_cards VALUES(?,?,?,?)",
                    (manifest.run_id, position, card.id, card_id),
                )
                cards.append(card_id)
            return tuple(cards)

    @staticmethod
    def _state(db: sqlite3.Connection, card_id: str) -> State:
        bindings = db.execute(
            "SELECT o.id,s.current_observation,s.withdrawn FROM bindings b "
            "JOIN observations o ON o.id=b.observation_id "
            "JOIN sources s ON s.source_key=o.source_key WHERE b.card_id=?",
            (card_id,),
        ).fetchall()
        if not bindings:
            raise ValueError("unknown card")
        if any(row[2] for row in bindings):
            return "withdrawn"
        if any(row[0] != row[1] for row in bindings):
            return "stale"
        latest = db.execute(
            "SELECT decision FROM reviews WHERE card_id=? ORDER BY id DESC LIMIT 1", (card_id,)
        ).fetchone()
        if latest is None:
            return "candidate"
        return "supported" if latest[0] == "supported" else "rejected"

    def current_state(self, card_id: str) -> State:
        with self._db() as db:
            return self._state(db, card_id)

    def review(self, card_id: str, *, decision: Decision) -> None:
        """Record a local owner's review decision, never an independently proven fact."""
        if decision not in ("supported", "rejected"):
            raise ValueError("invalid review decision")
        with self._db() as db:
            if self._state(db, card_id) in ("stale", "withdrawn"):
                raise ValueError("card bindings are no longer current")
            db.execute(
                "INSERT INTO reviews(card_id,decision) VALUES(?,?)", (card_id, decision)
            )

    def review_history(self, card_id: str) -> list[str]:
        with self._db() as db:
            self._state(db, card_id)
            return [
                str(row[0])
                for row in db.execute(
                    "SELECT decision FROM reviews WHERE card_id=? ORDER BY id", (card_id,)
                )
            ]

    def withdraw(self, source_key: str) -> None:
        """Irreversible local tombstone, not physical deletion or a license change."""
        with self._db() as db:
            result = db.execute(
                "UPDATE sources SET withdrawn=1 WHERE source_key=?", (source_key,)
            )
            if result.rowcount != 1:
                raise ValueError("unknown source")
