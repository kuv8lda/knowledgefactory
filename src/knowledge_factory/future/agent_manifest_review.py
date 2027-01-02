"""Review-only agent candidate envelope. No storage, provider, or sharing authority."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from typing import Any, Literal, NoReturn
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..core.operations import canonical_json
from ..core.source_identity import youtube_source
from .research import Request, Source

MAX_MANIFEST_BYTES = 128 * 1024
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?Z\Z")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_GIT_SHA = re.compile(r"[0-9a-f]{40}\Z")
_TEXT_SHA = re.compile(r"[0-9a-f]{64}\Z")
_GITHUB_KEY = re.compile(r"github:([a-z0-9][a-z0-9-]{0,38})/([a-z0-9_.-]{1,100})\Z")
_PUBLIC_HOST = re.compile(r"(?:[a-z0-9][a-z0-9-]*\.)+[a-z][a-z0-9-]{1,62}\Z")


def _utc(value: str) -> datetime:
    if _TIMESTAMP.fullmatch(value) is None:
        raise ValueError("use an observed UTC timestamp with minute or second precision")
    return datetime.fromisoformat(value[:-1] + "+00:00")


def _public_label(value: str) -> None:
    if not value.strip() or value != value.strip() or any(ord(char) < 32 for char in value):
        raise ValueError("expected bounded plain reference metadata")


def _check_source_key(key: str, url: str) -> None:
    # Validate canonical reference syntax, not source existence or authorization.
    if key.startswith("youtube:"):
        if youtube_source(key.removeprefix("youtube:")).citation_url != url:
            raise ValueError("YouTube source identity mismatch")
        return
    if match := _GITHUB_KEY.fullmatch(key):
        owner, repository = match.groups()
        if repository in (".", "..") or repository.endswith(".git"):
            raise ValueError("invalid GitHub repository identity")
        if url != f"https://github.com/{owner}/{repository}":
            raise ValueError("GitHub source identity mismatch")
        return
    if (
        not url.isascii()
        or "\\" in url
        or any(char.isspace() or ord(char) < 32 for char in url)
    ):
        raise ValueError("use a canonical HTTPS reference")
    parsed = urlsplit(url)
    host = parsed.hostname
    if (
        parsed.scheme != "https"
        or not host
        or parsed.netloc != host
        or parsed.username is not None
        or parsed.password is not None
        or _PUBLIC_HOST.fullmatch(host) is None
        or host.endswith((".local", ".internal"))
        or "?" in url
        or "#" in url
    ):
        raise ValueError("use an HTTPS reference without credentials, query, or fragment")
    expected = "web:" + hashlib.sha256(url.encode()).hexdigest()
    if key != expected:
        raise ValueError("web source identity mismatch")


class _ReviewModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class AgentSource(_ReviewModel):
    key: str = Field(min_length=1, max_length=180)
    url: str = Field(min_length=1, max_length=1000)
    title: str = Field(min_length=1, max_length=400)
    retrieved_at: str
    published_date: str | None = None
    access_declared: Literal["metadata_only", "content_observed"]
    version_kind: Literal["unversioned_observation", "git_commit", "supplied_text_sha256"]
    version: str | None
    rights_scope: Literal["reference_only"]

    @model_validator(mode="after")
    def check_reference(self) -> AgentSource:
        _check_source_key(self.key, self.url)
        _public_label(self.title)
        retrieved = _utc(self.retrieved_at)
        if self.published_date is not None and (
            _DATE.fullmatch(self.published_date) is None
            or date.fromisoformat(self.published_date) > retrieved.date()
        ):
            raise ValueError("invalid declared publication date")
        if self.version_kind == "unversioned_observation":
            if self.version is not None:
                raise ValueError("do not invent a source revision")
        elif self.version_kind == "git_commit":
            if (
                not self.key.startswith("github:")
                or self.version is None
                or _GIT_SHA.fullmatch(self.version) is None
            ):
                raise ValueError("invalid declared Git revision")
        elif (
            self.access_declared != "content_observed"
            or self.version is None
            or _TEXT_SHA.fullmatch(self.version) is None
        ):
            raise ValueError("invalid declared source text revision")
        return self


class EvidenceLocator(_ReviewModel):
    source_key: str = Field(min_length=1, max_length=180)
    kind: Literal["metadata", "section", "timestamp_hint"]
    section: str | None = Field(default=None, min_length=1, max_length=200)
    start_ms: int | None = Field(default=None, ge=0, le=604_800_000)
    end_ms: int | None = Field(default=None, ge=0, le=604_800_000)

    @model_validator(mode="after")
    def check_locator(self) -> EvidenceLocator:
        if self.kind == "timestamp_hint":
            if (
                self.section is not None
                or self.start_ms is None
                or self.end_ms is None
                or self.end_ms <= self.start_ms
            ):
                raise ValueError("invalid candidate timestamp hint")
        elif self.start_ms is not None or self.end_ms is not None:
            raise ValueError("only timestamp hints may include time offsets")
        elif self.kind == "section":
            if self.section is None:
                raise ValueError("section locator is missing")
            _public_label(self.section)
        elif self.section is not None:
            raise ValueError("metadata locator cannot assert a section")
        return self


class CandidateCard(_ReviewModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,60}$")
    kind: Literal["tool", "method", "claim", "question"]
    subject_source_key: str = Field(min_length=1, max_length=180)
    statement: str = Field(min_length=1, max_length=600)
    status: Literal["candidate"]
    evidence: list[EvidenceLocator] = Field(min_length=1, max_length=5)


class AgentEvidenceManifest(_ReviewModel):
    schema_version: Literal["agent-evidence-v1"]
    run_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,60}$")
    generated_at: str
    question: str = Field(min_length=1, max_length=2000)
    purpose: str = Field(min_length=1, max_length=1000)
    research_kind: Literal[
        "causal",
        "science",
        "engineering",
        "procedure",
        "comparison",
        "history",
        "decision",
        "skill",
    ]
    query: str = Field(min_length=1, max_length=300)
    topic: str = Field(min_length=1, max_length=150)
    sources: list[AgentSource] = Field(min_length=1, max_length=64)
    cards: list[CandidateCard] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def check_bindings(self) -> AgentEvidenceManifest:
        generated = _utc(self.generated_at)
        for label in (self.question, self.purpose, self.query, self.topic):
            _public_label(label)
        sources = {source.key: source for source in self.sources}
        source_urls = {source.url for source in self.sources}
        if len(sources) != len(self.sources) or len(source_urls) != len(self.sources):
            raise ValueError("source references must be unique")
        if any(_utc(source.retrieved_at) > generated for source in self.sources):
            raise ValueError("source observation follows manifest generation")
        if len({card.id for card in self.cards}) != len(self.cards):
            raise ValueError("candidate IDs must be unique")
        for card in self.cards:
            _public_label(card.statement)
            if card.subject_source_key not in sources or (
                card.kind == "tool" and card.subject_source_key.startswith("youtube:")
            ):
                raise ValueError("candidate requires a declared subject reference")
            seen: set[str] = set()
            for locator in card.evidence:
                source = sources.get(locator.source_key)
                if source is None:
                    raise ValueError("unknown candidate evidence reference")
                if locator.kind != "metadata" and source.access_declared != "content_observed":
                    raise ValueError("content locator requires a declared content observation")
                if locator.kind == "timestamp_hint" and not source.key.startswith("youtube:"):
                    raise ValueError("timestamp hint requires a YouTube reference")
                identity = locator.model_dump_json()
                if identity in seen:
                    raise ValueError("duplicate candidate evidence reference")
                seen.add(identity)
        return self


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate manifest field")
        result[key] = value
    return result


def _invalid_constant(_: str) -> NoReturn:
    raise ValueError("invalid manifest numeric constant")


def parse_agent_manifest(raw: bytes) -> AgentEvidenceManifest:
    """Check untrusted bytes; acceptance never verifies a claim or grants rights."""
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_MANIFEST_BYTES:
        raise ValueError("manifest size exceeded")
    try:
        payload = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_invalid_constant,
        )
    except (UnicodeError, RecursionError, ValueError):
        raise ValueError("invalid candidate manifest JSON") from None
    try:
        return AgentEvidenceManifest.model_validate(payload)
    except ValueError:
        raise ValueError("invalid candidate manifest structure") from None


def project_research_request(manifest: AgentEvidenceManifest, *, deadline: int) -> Request:
    """Preview a compatible reference inventory; do not invoke enqueue or write a DB.

    Existing research verification requires unique quotes in supplied full
    primary text. The reference-only envelope has no such permission or text;
    its candidates, locators, and claimed versions stay outside the projection.
    """
    if (
        not isinstance(manifest, AgentEvidenceManifest)
        or type(deadline) is not int
        or deadline <= 0
    ):
        raise ValueError("explicit candidate manifest and deadline required")
    try:
        checked = AgentEvidenceManifest.model_validate(manifest.model_dump())
    except ValueError:
        raise ValueError("invalid candidate manifest structure") from None
    manifest_sha256 = hashlib.sha256(canonical_json(checked.model_dump(mode="json")).encode())
    version = "ae1:" + manifest_sha256.hexdigest()
    references: list[Source] = []
    for source in checked.sources:
        source_id = "src_" + hashlib.sha256(source.key.encode()).hexdigest()[:48]
        references.append(
            Source(
                id=source_id,
                url=source.url,
                title=source.title,
                kind="other",
                access="unavailable",
                topic=checked.topic,
                limitation=(
                    f"Agent-declared {source.access_declared}; reference only. "
                    "Source, evidence and rights not independently established."
                ),
                stance="context",
                line=source_id,
            )
        )
    return Request(
        question=checked.question,
        purpose=checked.purpose,
        kind=checked.research_kind,
        deadline=deadline,
        budget_nanos=0,
        query_version=version,
        queries=[checked.query],
        topics=[checked.topic],
        sources=references,
    )
