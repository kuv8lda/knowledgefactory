import json
import sqlite3
from pathlib import Path

import pytest

from knowledge_factory.__main__ import main
from knowledge_factory.core.paths import project_root
from knowledge_factory.core.sqlite_store import SQLiteStore


@pytest.fixture(autouse=True)
def clear_home_cache():
    project_root.cache_clear()
    yield
    project_root.cache_clear()


@pytest.mark.parametrize("json_mode", [False, True])
def test_reports_queue_from_explicit_path_without_leaking_legacy_error(
    tmp_path, monkeypatch, capsys, json_mode
):
    missing_home = tmp_path / "missing-home"
    monkeypatch.setenv("KNOWLEDGE_FACTORY_HOME", str(missing_home))
    path = tmp_path / "queue?#.sqlite3"
    marker = "KF_SYNTHETIC_PRIVATE_ERROR_17"
    with SQLiteStore(path) as store:
        store.enqueue("abcdefghijk")
        # Simulate the unstructured errors stored by prior versions.
        with store.connection:
            store.connection.execute("UPDATE queue SET last_error=?", (marker,))
        before = path.read_bytes()
        flags = ["--json"] if json_mode else []
        assert main(["queue-status", "--database", str(path), *flags]) == 0
        assert path.read_bytes() == before
    result = capsys.readouterr()
    assert marker not in result.out + result.err
    assert not missing_home.exists()
    if json_mode:
        summary = json.loads(result.out)
        assert summary["total"] == 1
        assert summary["by_status"] == {"pending": 1}
        assert summary["errors"][0]["error"] == "[redacted]"
    else:
        assert "total: 1" in result.out
        assert "pending: 1" in result.out
        assert "[redacted]" in result.out


def test_missing_default_and_explicit_database_create_nothing(tmp_path, monkeypatch, capsys):
    home = tmp_path / "missing-home"
    monkeypatch.setenv("KNOWLEDGE_FACTORY_HOME", str(home))
    assert main(["queue-status"]) == 2
    assert not home.exists()
    path = tmp_path / "missing" / "queue.sqlite3"
    assert main(["queue-status", "--database", str(path)]) == 2
    assert not path.parent.exists()
    assert "not found" in capsys.readouterr().err


@pytest.mark.parametrize("foreign_contents", [None, b"not SQLite"])
def test_foreign_database_is_untouched(tmp_path, capsys, foreign_contents):
    path = tmp_path / "foreign.sqlite3"
    if foreign_contents is None:
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE foreign_table (id INTEGER)")
        connection.close()
    else:
        path.write_bytes(foreign_contents)
    before = path.read_bytes()
    assert main(["queue-status", "--database", str(path)]) == 2
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
    assert "unreadable or incompatible" in capsys.readouterr().err


def test_retry_persists_only_safe_error_category(tmp_path: Path):
    with SQLiteStore(tmp_path / "queue.sqlite3") as store:
        store.enqueue("abcdefghijk")
        claim = store.claim("worker")
        assert claim is not None
        marker = "KF_SYNTHETIC_PRIVATE_ERROR_18"
        store.retry(claim, marker, error_class=marker)
        row = store.get(claim.video_id)
        assert row is not None
        assert row["last_error"] == "[redacted]"
        assert row["payload"]["error_class"] == "[redacted]"
