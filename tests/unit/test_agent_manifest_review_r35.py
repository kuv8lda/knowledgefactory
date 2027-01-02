"""R35: reference-only agent manifest review and existing research projection."""

import copy
import hashlib
import json

import pytest

from knowledge_factory.future import research
from knowledge_factory.future.agent_manifest_review import (
    MAX_MANIFEST_BYTES,
    parse_agent_manifest,
    project_research_request,
)

VIDEO = "youtube:AbCdEf12345"
REPO = "github:example-owner/example-tool"
WEB_URL = "https://example.com/guide"
WEB = "web:" + hashlib.sha256(WEB_URL.encode()).hexdigest()


def _manifest():
    return {
        "schema_version": "agent-evidence-v1",
        "run_id": "synthetic-run",
        "generated_at": "2027-01-02T10:45Z",
        "question": "Which example tool supplies a workflow?",
        "purpose": "Synthetic reference review only.",
        "research_kind": "comparison",
        "query": "example tool documentation",
        "topic": "tools",
        "sources": [
            {
                "key": VIDEO,
                "url": "https://www.youtube.com/watch?v=AbCdEf12345",
                "title": "Synthetic video",
                "retrieved_at": "2027-01-02T10:43Z",
                "published_date": "2027-01-01",
                "access_declared": "content_observed",
                "version_kind": "unversioned_observation",
                "version": None,
                "rights_scope": "reference_only",
            },
            {
                "key": REPO,
                "url": "https://github.com/example-owner/example-tool",
                "title": "Synthetic repository",
                "retrieved_at": "2027-01-02T10:44:00Z",
                "access_declared": "content_observed",
                "version_kind": "git_commit",
                "version": "a" * 40,
                "rights_scope": "reference_only",
            },
            {
                "key": WEB,
                "url": WEB_URL,
                "title": "Synthetic documentation metadata",
                "retrieved_at": "2027-01-02T10:44Z",
                "access_declared": "metadata_only",
                "version_kind": "unversioned_observation",
                "version": None,
                "rights_scope": "reference_only",
            },
        ],
        "cards": [
            {
                "id": "candidate-tool",
                "kind": "tool",
                "subject_source_key": REPO,
                "statement": "This fictional tool proposes a staged example workflow.",
                "status": "candidate",
                "evidence": [
                    {
                        "source_key": VIDEO,
                        "kind": "timestamp_hint",
                        "start_ms": 11000,
                        "end_ms": 29000,
                    },
                    {"source_key": REPO, "kind": "section", "section": "README.md#Workflow"},
                    {"source_key": WEB, "kind": "metadata"},
                ],
            }
        ],
    }


def _parse(payload):
    return parse_agent_manifest(json.dumps(payload).encode())


def test_reference_projection_uses_actual_existing_research_contract():
    manifest = _parse(_manifest())
    assert manifest.cards[0].evidence[0].start_ms == 11000
    assert manifest.sources[0].version is None
    request = project_research_request(manifest, deadline=1800000000)
    assert isinstance(request, research.Request)
    assert request.budget_nanos == 0
    assert len(request.sources) == 3
    assert len({source.id for source in request.sources}) == 3
    assert [source.url for source in request.sources] == [source.url for source in manifest.sources]
    assert all(
        source.access == "unavailable"
        and source.kind == "other"
        and source.stance == "context"
        and not source.text
        and not source.quote
        and not source.interpretation
        for source in request.sources
    )
    again = project_research_request(_parse(_manifest()), deadline=1800000000)
    assert request.model_dump() == again.model_dump()
    assert request.query_version.startswith("ae1:") and len(request.query_version) == 68
    changed = _manifest()
    changed["cards"][0]["statement"] = "A revised synthetic candidate."
    revision = project_research_request(_parse(changed), deadline=1800000000)
    assert revision.query_version != request.query_version
    assert revision.sources == request.sources


def test_projection_remains_partial_in_existing_private_dossier(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "research.sqlite3"
    request = project_research_request(_parse(_manifest()), deadline=1800000000)
    assert not path.exists()
    key = research.enqueue(path, request)
    assert research.enqueue(path, request) == key
    for _ in request.sources:
        assert research.advance(path, now=100) == key
    assert research.advance(path, now=100) is None
    result = research.dossier(path, key)
    assert result["status"] == "partial"
    assert result["queue_status"] == "finished"
    assert result["spent_nanos"] == result["budget_nanos"] == 0
    assert result["reading"] == []
    assert len(result["sources"]) == 3
    assert all(not source["quote_verified_in_supplied_text"] for source in result["sources"])
    assert "This fictional tool proposes" not in json.dumps(result)


@pytest.mark.parametrize(
    "case",
    [
        "raw_text",
        "asserted_verification",
        "shared_rights",
        "orphan_evidence",
        "duplicate_source",
        "timestamp_without_content",
        "reversed_time",
        "retrieved_in_future",
        "credential_url",
        "private_host",
        "wrong_source_id",
        "wrong_version_kind",
        "duplicate_card",
    ],
)
def test_invalid_candidate_manifest_rejected(case):
    payload = _manifest()
    if case == "raw_text":
        payload["sources"][0]["raw_text"] = "Not authorized for this envelope"
    elif case == "asserted_verification":
        payload["cards"][0]["status"] = "verified"
    elif case == "shared_rights":
        payload["sources"][0]["rights_scope"] = "shared"
    elif case == "orphan_evidence":
        payload["cards"][0]["evidence"][0]["source_key"] = "youtube:AbCdEf99999"
    elif case == "duplicate_source":
        payload["sources"].append(copy.deepcopy(payload["sources"][0]))
    elif case == "timestamp_without_content":
        payload["sources"][0]["access_declared"] = "metadata_only"
    elif case == "reversed_time":
        payload["cards"][0]["evidence"][0]["end_ms"] = 1000
    elif case == "retrieved_in_future":
        payload["sources"][0]["retrieved_at"] = "2027-01-02T10:46Z"
    elif case in ("credential_url", "private_host"):
        url = (
            WEB_URL + "?token=private-placeholder"
            if case == "credential_url"
            else "https://127.0.0.1/guide"
        )
        key = "web:" + hashlib.sha256(url.encode()).hexdigest()
        payload["sources"][2].update(url=url, key=key)
        payload["cards"][0]["evidence"][2]["source_key"] = key
    elif case == "wrong_source_id":
        payload["sources"][0]["url"] = "https://www.youtube.com/watch?v=AbCdEf99999"
    elif case == "wrong_version_kind":
        payload["sources"][0]["version_kind"] = "git_commit"
        payload["sources"][0]["version"] = "a" * 40
    else:
        payload["cards"].append(copy.deepcopy(payload["cards"][0]))
    with pytest.raises(ValueError):
        _parse(payload)


def test_json_size_duplicate_fields_and_mutated_model_fail_closed():
    raw = json.dumps(_manifest()).encode()
    dup = raw.replace(
        b'"schema_version":', b'"schema_version":"agent-evidence-v1","schema_version":', 1
    )
    with pytest.raises(ValueError):
        parse_agent_manifest(dup)
    with pytest.raises(ValueError):
        parse_agent_manifest(b"x" * (MAX_MANIFEST_BYTES + 1))
    manifest = _parse(_manifest())
    manifest.sources.append(manifest.sources[0])
    with pytest.raises(ValueError):
        project_research_request(manifest, deadline=1800000000)
