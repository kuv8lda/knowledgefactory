"""Owner-controlled local memory with explicit evidence and hypothesis revisions."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..core.operations import canonical_json

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,60}$")
    kind: Literal["episode", "hypothesis", "project", "skill", "blueprint"]
    evidence: list[str] = Field(default_factory=list, max_length=50)
    origin: Literal["owner", "model"] = "owner"
    event: str = Field(default="", max_length=8000)
    interpretation: str = Field(default="", max_length=8000)
    prediction: str = Field(default="", max_length=2000)
    alternative: str = Field(default="", max_length=2000)
    refutation: str = Field(default="", max_length=2000)
    step: str = Field(default="", max_length=2000)
    stop_condition: str = Field(default="", max_length=2000)
    outcome: str = Field(default="", max_length=2000)
    status: Literal[
        "recorded",
        "proposed",
        "testing",
        "supported",
        "weakened",
        "rejected",
        "unresolved",
        "declined",
        "paused",
        "completed",
        "explains",
        "assisted",
        "independent",
        "transfers",
        "knows_limit",
    ] = "recorded"


@contextmanager
def _connect(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    if path.stat().st_mode & 0o077:
        raise PermissionError("private memory requires owner-only permissions")
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS records(id TEXT PRIMARY KEY, kind TEXT, revision INTEGER, payload TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS revisions(id TEXT REFERENCES records(id) ON DELETE CASCADE, revision INTEGER, payload TEXT, PRIMARY KEY(id,revision))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS links(child TEXT REFERENCES records(id) ON DELETE CASCADE, parent TEXT REFERENCES records(id) ON DELETE CASCADE, PRIMARY KEY(child,parent))"
            )
            yield db


def _remove(db: sqlite3.Connection, key: str, *, include: bool) -> int:
    result = db.execute(
        "WITH RECURSIVE affected(id) AS (SELECT ? UNION SELECT child FROM links JOIN affected ON parent=affected.id) "
        "SELECT id FROM affected WHERE id!=? OR ?",
        (key, key, include),
    ).fetchall()
    db.executemany("DELETE FROM records WHERE id=?", result)
    return len(result)


def save(path: Path, record: Record, *, approved: bool = False) -> int:
    if record.kind == "episode" and (
        not record.event or record.evidence or record.origin != "owner"
    ):
        raise ValueError("episodes require an owner observation without derived inputs")
    if record.status in ("testing", "supported", "weakened") and record.kind != "hypothesis":
        raise ValueError("experiment outcomes belong to hypotheses")
    if record.status == "testing" and (
        not approved
        or not all((record.prediction, record.step, record.stop_condition, record.refutation))
    ):
        raise ValueError("testing requires explicit selection and a bounded plan")
    if record.status in ("supported", "weakened") and (
        not approved or len(set(record.evidence)) < 2 or not record.outcome
    ):
        raise ValueError("a conclusion requires owner confirmation and independent observations")
    if record.kind in ("blueprint", "skill") and not approved:
        raise ValueError("the owner confirms changes to goals and skill assessments")
    with _connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute(
            "SELECT kind,revision,payload FROM records WHERE id=?", (record.id,)
        ).fetchone()
        if old is not None and old[0] != record.kind:
            raise ValueError("record kind is immutable")
        payload = canonical_json(record.model_dump())
        if old is not None and old[2] == payload:
            return int(old[1])
        if old is not None and record.kind == "hypothesis":
            original = json.loads(old[2])
            if original["event"] != record.event or original["origin"] != record.origin:
                raise ValueError("hypothesis author and original statement are immutable")
            if record.status in ("supported", "weakened") and original["status"] != "testing":
                raise ValueError("record the selected test before its outcome")
        if record.status in ("supported", "weakened") and old is None:
            raise ValueError("record the selected test before its outcome")
        observations = set()
        for parent in set(record.evidence):
            found = db.execute("SELECT kind,payload FROM records WHERE id=?", (parent,)).fetchone()
            if parent == record.id or found is None or found[0] != "episode":
                raise ValueError("evidence must refer to an existing episode")
            observations.add(" ".join(json.loads(found[1])["event"].casefold().split()))
        if record.status in ("supported", "weakened") and len(observations) < 2:
            raise ValueError("duplicate accounts do not corroborate a hypothesis")
        if old is not None and record.kind == "episode":
            _remove(db, record.id, include=False)
            db.execute("DELETE FROM revisions WHERE id=?", (record.id,))
        revision = 1 if old is None else old[1] + 1
        db.execute(
            "INSERT INTO records VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,payload=excluded.payload",
            (record.id, record.kind, revision, payload),
        )
        db.execute("INSERT INTO revisions VALUES (?,?,?)", (record.id, revision, payload))
        db.executemany(
            "INSERT OR IGNORE INTO links VALUES (?,?)",
            ((record.id, parent) for parent in sorted(set(record.evidence))),
        )
    return int(revision)


def delete(path: Path, key: str) -> int:
    if not path.is_file():
        return 0
    with _connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM records WHERE id=?", (key,)).fetchone() is None:
            return 0
        return _remove(db, key, include=True)


def inspect_record(path: Path, key: str) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError("private record unavailable")
    with _connect(path) as db:
        row = db.execute("SELECT revision,payload FROM records WHERE id=?", (key,)).fetchone()
        if row is None:
            raise ValueError("private record unavailable")
        return {"revision": row[0], **json.loads(row[1])}


def guidance(
    intent: Literal["record", "understand", "practice"], *, independent: bool = False
) -> str:
    if intent == "record":
        return "Достаточно сохранить наблюдение."
    if intent == "understand":
        return "Какой факт мог бы изменить объяснение? Одного события недостаточно для вывода о закономерности."
    if independent:
        return "Попробуйте новый случай самостоятельно и проверьте границу применимости."
    return "При желании коротко отрепетируйте свой вариант. Его можно изменить, отложить или оставить без действия."
