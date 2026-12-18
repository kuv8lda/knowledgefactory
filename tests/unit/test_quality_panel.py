"""Score the fixed synthetic quote panel and a separate accelerated calendar."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.pipeline.digest import freeze_digest
from knowledge_factory.pipeline.evidence import Cue, verify_quote


def test_fixed_quote_panel():
    panel = json.loads(
        (Path(__file__).parents[1] / "fixtures" / "personal_quality_v1.json").read_text()
    )
    counts = dict.fromkeys(("tp", "fp", "fn", "tn"), 0)
    mismatches = []
    for case in panel["cases"]:
        result = verify_quote(case["quote"], case["timestamp"], [Cue(*row) for row in case["cues"]])
        predicted = result is not None
        expected = case["expected"]
        if predicted != expected:
            mismatches.append(case["id"])
        counts[
            {(True, True): "tp", (True, False): "fp", (False, True): "fn", (False, False): "tn"}[
                (predicted, expected)
            ]
        ] += 1
    p = counts["tp"] + counts["fp"]
    r = counts["tp"] + counts["fn"]
    print(
        json.dumps(
            {
                "version": panel["version"],
                **counts,
                "precision": counts["tp"] / p if p else None,
                "recall": counts["tp"] / r if r else None,
                "mismatches": mismatches,
            },
            sort_keys=True,
        )
    )
    assert mismatches == []


def test_sixty_simulated_days_keep_alerts_bounded_without_provider_activity(tmp_path):
    path = tmp_path / "queue.sqlite3"
    start = datetime(2026, 1, 1, 23, tzinfo=UTC)
    days = []
    for offset in range(60):
        with SQLiteStore(path) as db:
            now = start + timedelta(days=offset)
            result = freeze_digest(db, None, "Europe/Moscow", now=now)
            assert result.issue_id is None
            if result.alert_due:
                days.append(offset)
    with SQLiteStore(path) as db:
        assert db.connection.execute("SELECT count(*) FROM operations").fetchone()[0] == 0
        assert db.connection.execute("SELECT count(*) FROM daily_digests").fetchone()[0] == 0
    assert days == list(range(0, 60, 7))
