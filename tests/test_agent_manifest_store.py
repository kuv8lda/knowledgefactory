"""Local reference-only candidate storage, using synthetic references only."""

import json
import sqlite3

import pytest

from knowledge_factory.future.agent_manifest_review import parse_agent_manifest


def envelope(run="r1", retrieved="2027-01-02T00:01Z", revision="a" * 40):
    return {
        "schema_version": "agent-evidence-v1",
        "run_id": run,
        "generated_at": "2027-01-02T00:10Z",
        "question": "Can this example help?",
        "purpose": "Synthetic storage test",
        "research_kind": "skill",
        "query": "example",
        "topic": "example",
        "sources": [
            {
                "key": "github:example/example",
                "url": "https://github.com/example/example",
                "title": "Synthetic repository",
                "retrieved_at": retrieved,
                "access_declared": "content_observed",
                "version_kind": "git_commit",
                "version": revision,
                "rights_scope": "reference_only",
            }
        ],
        "cards": [
            {
                "id": "local1",
                "kind": "tool",
                "subject_source_key": "github:example/example",
                "statement": "Synthetic capability, not a fact.",
                "status": "candidate",
                "evidence": [
                    {
                        "source_key": "github:example/example",
                        "kind": "section",
                        "section": "README",
                    }
                ],
            }
        ],
    }


def raw(payload):
    return json.dumps(payload).encode()


@pytest.fixture
def own_store(tmp_path):
    from knowledge_factory.future.agent_manifest_store import LocalManifestStore

    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    path = directory / "references.sqlite"
    return LocalManifestStore(path), path


def test_replay_dedup_and_persistence(own_store):
    from knowledge_factory.future.agent_manifest_store import LocalManifestStore

    store, path = own_store
    first = store.import_manifest(raw(envelope()), reference_storage_approved=True)
    assert store.import_manifest(raw(envelope()), reference_storage_approved=True) == first
    other = envelope(run="r2")
    other["cards"][0]["id"] = "different-local-id"
    assert store.import_manifest(raw(other), reference_storage_approved=True) == first
    restored = LocalManifestStore(path)
    assert restored.current_state(first[0]) == "candidate"
    assert restored.review_history(first[0]) == []
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM manifests").fetchone()[0] == 2


def test_review_does_not_transfer_to_new_version_or_after_withdrawal(own_store):
    store, _ = own_store
    old = store.import_manifest(raw(envelope()), reference_storage_approved=True)[0]
    store.review(old, decision="supported")
    assert store.current_state(old) == "supported"
    revised = envelope(run="r2", retrieved="2027-01-02T00:02Z", revision="b" * 40)
    new = store.import_manifest(raw(revised), reference_storage_approved=True)[0]
    assert new != old
    assert store.current_state(old) == "stale"
    assert store.review_history(old) == ["supported"]
    assert store.current_state(new) == "candidate"
    with pytest.raises(ValueError):
        store.review(old, decision="supported")
    store.review(new, decision="rejected")
    assert store.current_state(new) == "rejected"
    store.withdraw("github:example/example")
    assert store.current_state(new) == "withdrawn"
    assert store.current_state(old) == "withdrawn"
    assert store.review_history(new) == ["rejected"]
    with pytest.raises(ValueError):
        store.review(new, decision="supported")
    with pytest.raises(ValueError):
        store.import_manifest(raw(revised), reference_storage_approved=True)


def test_out_of_order_observation_cannot_restore_old_card(own_store):
    store, _ = own_store
    new = store.import_manifest(
        raw(envelope(run="r2", retrieved="2027-01-02T00:02Z", revision="b" * 40)),
        reference_storage_approved=True,
    )[0]
    old = store.import_manifest(raw(envelope()), reference_storage_approved=True)[0]
    assert store.current_state(new) == "candidate"
    assert store.current_state(old) == "stale"


def test_conflicting_run_and_same_observation_are_atomic(own_store):
    store, path = own_store
    first = envelope()
    card = store.import_manifest(raw(first), reference_storage_approved=True)[0]
    first["cards"][0]["statement"] = "Other statement"
    with pytest.raises(ValueError):
        store.import_manifest(raw(first), reference_storage_approved=True)
    conflict = envelope(run="r2", revision="b" * 40)
    with pytest.raises(ValueError):
        store.import_manifest(raw(conflict), reference_storage_approved=True)
    assert store.current_state(card) == "candidate"
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM manifests").fetchone()[0] == 1


def test_storage_requires_explicit_approval_and_revalidates(own_store):
    store, path = own_store
    candidate = envelope()
    assert parse_agent_manifest(raw(candidate)).run_id == "r1"
    with pytest.raises(ValueError):
        store.import_manifest(raw(candidate), reference_storage_approved=False)
    candidate["sources"][0]["rights_scope"] = "full"
    with pytest.raises(ValueError):
        store.import_manifest(raw(candidate), reference_storage_approved=True)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM manifests").fetchone()[0] == 0


def test_existing_unrelated_db_untouched(tmp_path):
    from knowledge_factory.future.agent_manifest_store import LocalManifestStore

    directory = tmp_path / "private"
    directory.mkdir(mode=0o700)
    path = directory / "not-ours.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE unrelated (id INTEGER)")
    path.chmod(0o600)
    with pytest.raises(ValueError):
        LocalManifestStore(path)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_master").fetchall() == [("unrelated",)]


def test_search_reference_corpus_and_topic_filters(own_store):
    store, _ = own_store
    payload = envelope()
    payload["sources"][0]["title"] = "Тестовая библиотека"
    payload["topic"] = "Инструменты"
    first = store.import_manifest(raw(payload), reference_storage_approved=True)[0]
    other = envelope(run="r2")
    other["sources"] = payload["sources"]
    other["topic"] = "Методы"
    other["cards"][0]["statement"] = "Other synthetic example."
    second = store.import_manifest(raw(other), reference_storage_approved=True)[0]
    store.review(first, decision="supported")
    hits = store.search(query="БИБЛИОТЕКА", topic="инструменты").hits
    assert [hit.card_id for hit in hits] == [first]
    assert hits[0].state == "supported"
    assert hits[0].title == "Тестовая библиотека"
    assert hits[0].source_keys == ("github:example/example",)
    assert {hit.card_id for hit in store.search(query="github:example").hits} == {first, second}
    assert [hit.card_id for hit in store.search(query="Other synthetic").hits] == [second]
    assert not store.search(query="missing").hits


def test_search_never_returns_rejected_stale_or_withdrawn_evidence(own_store):
    store, _ = own_store
    payload = envelope()
    original = store.import_manifest(raw(payload), reference_storage_approved=True)[0]
    store.review(original, decision="rejected")
    assert not store.search(query="Synthetic").hits
    updated = envelope(run="r2", retrieved="2027-01-02T00:02Z", revision="b" * 40)
    next_id = store.import_manifest(raw(updated), reference_storage_approved=True)[0]
    assert [hit.card_id for hit in store.search().hits] == [next_id]
    assert store.current_state(original) == "stale"
    store.withdraw("github:example/example")
    assert not store.search().hits
    assert store.review_history(original) == ["rejected"]


def test_search_pages_and_bounded_sparse_scan(own_store):
    store, _ = own_store
    ids = set()
    for batch in range(3):
        data = envelope(run=f"batch{batch}")
        template = data["cards"][0]
        data["cards"] = [
            {**template, "id": f"card{n}", "statement": f"Candidate {batch}-{n}"}
            for n in range(75)
        ]
        ids.update(store.import_manifest(raw(data), reference_storage_approved=True))
    assert len(ids) == 225
    found = []
    cursor = ""
    for _ in range(10):
        page = store.search(limit=30, after_card_id=cursor)
        found.extend(hit.card_id for hit in page.hits)
        if page.next_cursor is None:
            break
        cursor = page.next_cursor
    assert found == sorted(ids)
    empty = store.search(query="missing")
    assert not empty.hits
    assert empty.next_cursor == sorted(ids)[199]
    assert store.search(query="missing", after_card_id=empty.next_cursor).next_cursor is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": 101},
        {"limit": True},
        {"query": "x" * 301},
        {"topic": ""},
        {"after_card_id": "not-a-card"},
    ],
)
def test_search_rejects_unbounded_parameters(own_store, kwargs):
    store, _ = own_store
    with pytest.raises(ValueError):
        store.search(**kwargs)
