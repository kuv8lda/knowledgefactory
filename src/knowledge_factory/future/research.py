"""Resumable research over an explicitly supplied source manifest."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..core.operations import canonical_json, request_fingerprint

if TYPE_CHECKING:
    from collections.abc import Iterator


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,60}$")
    url: str
    title: str = Field(min_length=1, max_length=400)
    kind: Literal["primary", "review", "other"]
    access: Literal["full", "abstract", "unavailable"]
    section: str = Field(default="", max_length=200)
    text: str = Field(default="", max_length=100_000)
    quote: str = Field(default="", max_length=2000)
    topic: str = Field(min_length=1, max_length=150)
    interpretation: str = Field(default="", max_length=1000)
    limitation: str = Field(min_length=1, max_length=1000)
    stance: Literal["supports", "contradicts", "context"]
    line: str = Field(min_length=1, max_length=150)
    cites: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        url = urlsplit(value)
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("use an HTTPS source URL without credentials")
        return value


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    question: str = Field(min_length=1, max_length=2000)
    purpose: str = Field(min_length=1, max_length=1000)
    kind: Literal[
        "causal",
        "science",
        "engineering",
        "procedure",
        "comparison",
        "history",
        "decision",
        "skill",
    ]
    deadline: int = Field(gt=0)
    budget_nanos: int = Field(ge=0, le=10**15)
    query_version: str = Field(min_length=1, max_length=80)
    queries: list[str] = Field(min_length=1, max_length=20)
    topics: list[str] = Field(min_length=1, max_length=7)
    known_topics: list[str] = Field(default_factory=list, max_length=20)
    owner_gaps: list[str] = Field(default_factory=list, max_length=20)
    sources: list[Source] = Field(default_factory=list, max_length=64)

    @model_validator(mode="after")
    def unique_sources(self) -> Request:
        if len({s.id for s in self.sources}) != len(self.sources):
            raise ValueError("source IDs must be unique")
        if len({s.url for s in self.sources}) != len(self.sources):
            raise ValueError("source URLs must be unique")
        if len(set(self.topics)) != len(self.topics) or any(
            s.topic not in self.topics for s in self.sources
        ):
            raise ValueError("each source must belong to a unique declared topic")
        return self


@contextmanager
def _connect(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    if path.stat().st_mode & 0o077:
        raise PermissionError("research database must have private permissions")
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, request TEXT, deadline INTEGER, cursor INTEGER DEFAULT 0, status TEXT DEFAULT 'queued')"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS results (job TEXT REFERENCES jobs(id), ordinal INTEGER, result TEXT, PRIMARY KEY(job,ordinal))"
            )
            yield db


def enqueue(path: Path, request: Request) -> str:
    payload = request.model_dump(mode="json")
    key = request_fingerprint(payload)
    with _connect(path) as db:
        db.execute(
            "INSERT OR IGNORE INTO jobs(id,request,deadline) VALUES (?,?,?)",
            (key, canonical_json(payload), request.deadline),
        )
    return key


def advance(path: Path, *, now: float | None = None) -> str | None:
    if not path.is_file():
        return None
    clock = time.time() if now is None else now
    with _connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE jobs SET status='partial' WHERE status='queued' AND deadline<=?", (clock,)
        )
        row = db.execute(
            "SELECT id,request,cursor FROM jobs WHERE status='queued' ORDER BY deadline,rowid LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        key, payload, cursor = row
        sources = json.loads(payload)["sources"]
        if cursor == len(sources):
            db.execute("UPDATE jobs SET status='finished' WHERE id=?", (key,))
            return str(key)
        source = sources[cursor]
        text = source["text"]
        start = text.find(source["quote"]) if source["quote"] else -1
        verified = (
            source["access"] == "full"
            and source["kind"] == "primary"
            and bool(source["section"])
            and start >= 0
            and text.find(source["quote"], start + 1) < 0
        )
        result = {k: v for k, v in source.items() if k != "text"}
        result["text_sha256"] = hashlib.sha256(text.encode()).hexdigest()
        result["quote_verified_in_supplied_text"] = verified
        if not verified:
            result.pop("quote")
        db.execute("INSERT INTO results VALUES (?,?,?)", (key, cursor, canonical_json(result)))
        db.execute(
            "UPDATE jobs SET cursor=cursor+1,status=? WHERE id=?",
            ("finished" if cursor + 1 == len(sources) else "queued", key),
        )
        return str(key)


def dossier(path: Path, key: str) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError("research dossier unavailable")
    with _connect(path) as db:
        row = db.execute("SELECT request,status FROM jobs WHERE id=?", (key,)).fetchone()
        if row is None:
            raise ValueError("research dossier unavailable")
        request = json.loads(row[0])
        sources = [
            json.loads(result[0])
            for result in db.execute(
                "SELECT result FROM results WHERE job=? ORDER BY ordinal", (key,)
            )
        ]
    verified = [s for s in sources if s["quote_verified_in_supplied_text"]]
    reading = sorted(
        verified, key=lambda source: (source["stance"] != "contradicts", source["id"])
    )[:3]
    inventory = []
    for topic in request["topics"]:
        relevant = [s for s in verified if s["topic"] == topic]
        labels = []
        if topic not in request["known_topics"]:
            labels.append("absent_from_declared_profile")
        if topic in request["owner_gaps"]:
            labels.append("owner_declared_gap")
        if not relevant:
            labels.append("no_verified_excerpt_in_manifest")
        if {s["stance"] for s in relevant} >= {"supports", "contradicts"}:
            labels.append("competing_accounts")
        inventory.append(
            {
                "topic": topic,
                "labels": labels,
                "independent_lines_declared": sorted({s["line"] for s in relevant}),
                "source_ids": [s["id"] for s in relevant],
                "next_check": "Read the primary accounts and compare their methods and conditions.",
            }
        )
    graph = [{"from": s["id"], "to": target} for s in sources for target in s["cites"]]
    return {
        "id": key,
        "status": "completed" if row[1] == "finished" and len(reading) >= 2 else "partial",
        "queue_status": row[1],
        "question": request["question"],
        "purpose": request["purpose"],
        "kind": request["kind"],
        "deadline": request["deadline"],
        "budget_nanos": request["budget_nanos"],
        "spent_nanos": 0,
        "query_version": request["query_version"],
        "queries": request["queries"],
        "source_mode": "supplied_manifest",
        "sources": sources,
        "citation_edges_declared": graph,
        "reading": [s["id"] for s in reading],
        "knowledge_gaps": inventory,
        "study_questions": [
            "Which five models do specialists share?",
            "Where do specialists substantially disagree?",
            "Which ten tasks distinguish understanding from recall?",
        ],
    }


def search_corpus(database: Path, query: str) -> list[dict[str, Any]]:
    """Read matching proof excerpts from the existing corpus without copying them."""
    from ..core.sqlite_store import SQLiteStore
    from ..pipeline.evidence import PROOF_VERSION

    query = query.strip().lower()
    if not 2 <= len(query) <= 200:
        raise ValueError("enter a search phrase between 2 and 200 characters")
    if not database.is_file():
        return []
    with SQLiteStore(database, read_only=True) as store:
        return [
            dict(row)
            for row in store.connection.execute(
                "SELECT m.id AS mechanism_id,m.statement,p.video_id,p.revision,p.quote,c.start_sec "
                "FROM evidence_proofs p JOIN mechanisms m ON m.id=p.mechanism_id "
                "JOIN queue q ON q.video_id=p.video_id AND q.status IN ('extracted','done') "
                "AND q.payload_json ->> '$.transcript_sha256'=p.revision "
                "JOIN cues c ON c.video_id=p.video_id AND c.transcript_sha256=p.revision "
                "AND c.cue_index=p.first_cue "
                "JOIN evidence e ON e.mechanism_id=p.mechanism_id AND e.video_id=p.video_id "
                "AND e.transcript_sha256=p.revision AND e.cue_index=p.first_cue AND e.quote=p.quote "
                "WHERE p.algorithm=? AND e.verification_status IN ('verified','verified_fuzzy') "
                "AND (instr(lower(m.statement),?)>0 OR instr(lower(p.quote),?)>0) "
                "ORDER BY p.checked_at DESC,m.id,p.video_id,c.start_sec LIMIT 20",
                (PROOF_VERSION, query, query),
            )
        ]
