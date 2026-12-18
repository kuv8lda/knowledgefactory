"""Local research and private memory regression checks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from knowledge_factory.__main__ import main
from knowledge_factory.future import private, research


def test_research_resumes_and_preserves_partial_deadline(tmp_path: Path) -> None:
    db = tmp_path / "research.sqlite3"
    quote = "Measurements were taken before and after the change."
    payload = {
        "question": "How does the design affect measurement?",
        "purpose": "Seminar",
        "kind": "comparison",
        "deadline": 100,
        "budget_nanos": 10,
        "query_version": "v1",
        "queries": ["measurement design"],
        "topics": ["design", "transfer"],
        "owner_gaps": ["transfer"],
        "sources": [
            {
                "id": "a",
                "url": "https://example.org/a",
                "title": "Experiment A",
                "kind": "primary",
                "access": "full",
                "section": "Methods",
                "text": quote,
                "quote": quote,
                "topic": "design",
                "line": "lab-a",
                "stance": "supports",
                "limitation": "Small sample",
            },
            {
                "id": "b",
                "url": "https://example.org/b",
                "title": "Experiment B",
                "kind": "primary",
                "access": "abstract",
                "quote": quote,
                "topic": "design",
                "line": "lab-b",
                "stance": "contradicts",
                "limitation": "Full text unavailable",
                "cites": ["a"],
            },
        ],
    }
    request = research.Request.model_validate(payload)
    ident = research.enqueue(db, request)
    assert research.enqueue(db, request) == ident
    assert research.advance(db, now=99) == ident
    before = research.dossier(db, ident)
    assert [row["id"] for row in before["sources"]] == ["a"]
    assert before["reading"] == ["a"]
    assert research.advance(db, now=100) is None
    finished = research.dossier(db, ident)
    assert finished["queue_status"] == finished["status"] == "partial"
    assert finished["spent_nanos"] == 0
    assert "owner_declared_gap" in finished["knowledge_gaps"][1]["labels"]
    updated = research.enqueue(db, request.model_copy(update={"deadline": 200}))
    for _ in range(2):
        assert research.advance(db, now=101) == updated
    assert "quote" not in research.dossier(db, updated)["sources"][1]


def test_private_revisions_refusal_and_transitive_erasure(tmp_path: Path) -> None:
    db = tmp_path / "pdi.sqlite3"
    private.save(db, private.Record(id="a", kind="episode", event="Stopped before the first step"))
    private.save(db, private.Record(id="b", kind="episode", event="Stopped before the first step"))
    trial = private.Record(
        id="test",
        kind="hypothesis",
        evidence=["a", "b"],
        event="First step may be unclear",
        prediction="Start sooner",
        alternative="Another deadline",
        refutation="No change",
        step="Name a reversible first step",
        stop_condition="Stop if it interferes",
        status="testing",
    )
    with pytest.raises(ValueError, match="explicit"):
        private.save(db, trial)
    assert private.save(db, trial, approved=True) == 1
    with pytest.raises(ValueError, match="duplicate accounts"):
        private.save(
            db,
            trial.model_copy(update={"status": "supported", "outcome": "Started"}),
            approved=True,
        )
    assert private.save(db, trial.model_copy(update={"status": "declined"})) == 2
    private.save(db, private.Record(id="a", kind="episode", event="Original account corrected"))
    with pytest.raises(ValueError, match="unavailable"):
        private.inspect_record(db, "test")
    assert private.inspect_record(db, "b")["event"] == "Stopped before the first step"
    assert private.delete(db, "a") == 1
    assert private.delete(db, "a") == 0
    assert db.stat().st_mode & 0o777 == 0o600


def test_cli_private_save_has_no_shared_writes_or_echo(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("KNOWLEDGE_FACTORY_HOME", str(tmp_path))
    path = tmp_path / "entry.json"
    marker = "PRIVATE_SYNTHETIC_DIARY_CONTENT"
    path.write_text(json.dumps({"id": "one", "kind": "episode", "event": marker}))
    assert main(["pdi", "save", str(path)]) == 0
    assert marker not in capsys.readouterr().out
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "config.local/research.sqlite3").exists()
    assert main(["pdi", "delete", "one"]) == 0
    assert main(["pdi", "show", "one"]) == 2
    assert marker not in capsys.readouterr().err


def test_private_guidance_and_empty_corpus_do_not_create_database(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("KNOWLEDGE_FACTORY_HOME", str(tmp_path))
    assert main(["research", "corpus", "measurement"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert main(["pdi", "guide", "practice", "--independent"]) == 0
    assert "самостоятельно" in capsys.readouterr().out
    assert not (tmp_path / "config.local").exists()


def test_research_advances_alongside_normal_worker_and_reads_prior_proofs(
    tmp_path, monkeypatch, capsys
) -> None:
    from test_digest import _facts

    from knowledge_factory import __main__ as cli
    from knowledge_factory.core import config, paths
    from knowledge_factory.core.sqlite_store import SQLiteStore

    monkeypatch.setenv("KNOWLEDGE_FACTORY_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "_setup_logger_if_needed", lambda _settings: None)
    monkeypatch.setattr(config, "get_settings", lambda: config.AppSettings())
    paths.project_root.cache_clear()
    try:
        queue_path = tmp_path / "data/state/queue.sqlite3"
        with SQLiteStore(queue_path) as queue:
            _facts(queue, monkeypatch, ("finance",))
        dossier_path = tmp_path / "config.local/research.sqlite3"
        request = research.Request.model_validate(
            {
                "question": "Can feedback be measured?",
                "purpose": "Workshop",
                "deadline": 4_000_000_000,
                "kind": "comparison",
                "budget_nanos": 0,
                "query_version": "v1",
                "queries": ["feedback"],
                "topics": ["feedback"],
                "sources": [
                    {
                        "id": key,
                        "url": f"https://example.org/{key}",
                        "title": f"Primary {key}",
                        "kind": "primary",
                        "access": "full",
                        "section": "Results",
                        "text": "Feedback was measured before the change.",
                        "quote": "Feedback was measured",
                        "topic": "feedback",
                        "line": key,
                        "stance": "context",
                        "limitation": "Short interval",
                    }
                    for key in ("first", "second")
                ],
            }
        )
        key = research.enqueue(dossier_path, request)
        assert cli.main(["run"]) == 0
        assert len(research.dossier(dossier_path, key)["sources"]) == 1
        with SQLiteStore(queue_path) as queue:
            assert (
                queue.connection.execute("SELECT count(*) FROM worker_heartbeat").fetchone()[0] == 1
            )
            assert queue.count() == 1
        assert cli.main(["run"]) == 0
        assert research.dossier(dossier_path, key)["status"] == "completed"
        capsys.readouterr()
        assert cli.main(["research", "corpus", "feedback"]) == 0
        rows = json.loads(capsys.readouterr().out)
        assert len(rows) == 1 and rows[0]["revision"]
        assert rows[0]["quote"].startswith("A finance example")
    finally:
        paths.project_root.cache_clear()


def test_explicit_metadata_lookup_is_bounded_and_never_promotes_to_evidence() -> None:
    import httpx

    from knowledge_factory.future.discovery import search_public

    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "message": {
                    "items": [
                        {
                            "DOI": "10.1234/fixture",
                            "title": ["Synthetic fixture"],
                            "reference": [{"DOI": "10.1234/parent"}, {"DOI": "invalid"}],
                        }
                    ]
                }
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        records = search_public("experimental controls", client)
    assert len(calls) == 1 and calls[0].url.host == "api.crossref.org"
    assert calls[0].url.params["rows"] == "15"
    assert records[0]["access"] == "metadata"
    assert records[0]["cited_dois"] == ["10.1234/parent"]
    assert "quote" not in records[0]
