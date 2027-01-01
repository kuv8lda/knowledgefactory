"""Synthetic Quick and persistent wave fixtures with an offline provider boundary."""

import json
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from knowledge_factory.core.config import AnnotationSettings, AppSettings
from knowledge_factory.core.llm import LlmClient
from knowledge_factory.core.operations import OperationLedger, Tariff
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.pipeline.quick import QUICK_VERSION, TEXT_VERSION, preview_spans, quick_step
from knowledge_factory.pipeline.waves import freeze_wave


def test_quick_preview_includes_middle_and_records_original_spans():
    text = "H" * 5000 + "the main thesis" + "T" * 5000
    config = AnnotationSettings(max_chars=900)
    spans = preview_spans(text, config)
    assert sum(end - start for start, end in spans) == 900
    assert text[spans[0][0] : spans[0][1]].startswith("HH")
    assert any("the main thesis" in text[start:end] for start, end in spans)
    assert all(left[1] <= right[0] for left, right in pairwise(spans))


def test_exact_quick_cache_keeps_original_cues_after_reopen(tmp_path, monkeypatch):
    path = tmp_path / "queue.sqlite3"
    client = LlmClient(AppSettings(OPENROUTER_API_KEY="synthetic"))
    client._throttle = lambda: None
    response = {
        "id": "synthetic-quick-receipt",
        "usage": {"cost": "0.000000002", "is_byok": False},
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        {
                            "annotation": "Check reused inputs early.",
                            "domain": "other",
                            "tags": ["feedback"],
                            "relevance": 3,
                            "quality": "medium",
                        }
                    )
                }
            }
        ],
    }
    create = Mock(return_value=SimpleNamespace(model_dump=lambda: response))
    monkeypatch.setattr(
        client.client,
        "with_options",
        lambda **kw: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    config = AnnotationSettings(max_chars=400)
    tariff = Tariff("fixture-v1", "fixture", 1, 1, 1)
    ids = ("abcdefghijk", "lmnopqrstuv")
    with SQLiteStore(path) as db:
        ledger = OperationLedger(db)
        ledger.configure("archive", 10_000)
        for i, video_id in enumerate(ids):
            db.enqueue(video_id)
            claim = db.claim("fetch", status="pending")
            assert claim is not None
            db.checkpoint_fetch(
                claim,
                {"transcript_sha256": f"fixture-vtt-{i}", "transcript_status": "ready"},
                [{"cue_index": 0, "start_sec": 1 + i, "end_sec": 2 + i, "text": "same text"}],
            )
        claim = db.claim("quick", status="fetched")
        assert claim is not None
        quick_step(db, ledger, client, claim, tariff, config)
    with SQLiteStore(path) as db:
        ledger = OperationLedger(db)
        claim = db.claim("quick-restart", status="fetched")
        assert claim is not None
        quick_step(db, ledger, client, claim, tariff, config)
        one, two = (db.get(video_id) for video_id in ids)
        assert one is not None and two is not None
        assert one["payload"]["quick"] == two["payload"]["quick"]
        assert [db.load_cues(video_id)[0]["start_sec"] for video_id in ids] == [1, 2]
        assert ledger.totals("archive")["spent"] == 2
        assert freeze_wave(db, "first", seed="s").pool == 1
    create.assert_called_once()


def _annotated(db, count, *, start=0):
    with db.connection:
        db.connection.executemany(
            "INSERT INTO queue(video_id,url,status,payload_json) VALUES (?, 'fixture','quick_done',?)",
            (
                (
                    f"v{i:010d}",
                    json.dumps(
                        {
                            "quick": {
                                "text_sha256": f"synthetic-sha-{i}",
                                "version": QUICK_VERSION,
                                "text_version": TEXT_VERSION,
                                "domain": "other" if i % 2 else "social",
                                "relevance": i % 5,
                            }
                        }
                    ),
                )
                for i in range(start, start + count)
            ),
        )


@pytest.mark.parametrize("count", [0, 3, 4999, 5000, 5001])
def test_frozen_wave_boundaries_and_tail_gets_precedence(tmp_path, count):
    path = tmp_path / "queue.sqlite3"
    with SQLiteStore(path) as db:
        _annotated(db, count)
        first = freeze_wave(db, "first", seed="s")
        assert first.pool == count
        assert len(first.selected) == min(count, 5000)
        assert len(set(first.selected)) == len(first.selected)
        _annotated(db, 3, start=count)
    with SQLiteStore(path) as db:
        assert freeze_wave(db, "first", seed="s") == first
        second = freeze_wave(db, "next", seed="s", size=1)
        assert not set(second.selected).intersection(first.selected)
        if count == 5001:
            tail = {f"v{i:010d}" for i in range(count)} - set(first.selected)
            assert set(second.selected) == tail
        assert second.pool == max(0, count - 5000) + 3


def test_seed_and_priorities_are_reproducible(tmp_path):
    selections = []
    for i, goal in enumerate(["other", "other", "social"]):
        with SQLiteStore(tmp_path / f"queue-{i}.sqlite3") as db:
            _annotated(db, 20)
            wave = freeze_wave(db, "first", seed="fixture", priorities={goal: 5}, size=4)
            assert wave.coverage[goal] == (10, 4)
            assert wave.pool == 20
            selections.append(wave.selected)
    assert selections[0] == selections[1]
    assert selections[0] != selections[2]


def test_quick_length_has_one_bounded_ledgered_same_model_repair(tmp_path, monkeypatch):
    client = LlmClient(AppSettings(OPENROUTER_API_KEY="synthetic"))
    client._throttle = lambda: None
    content = json.dumps(
        {
            "annotation": "Fixture statement.",
            "domain": "other",
            "tags": ["fixture"],
            "relevance": 1,
            "quality": "low",
        }
    )
    responses = [
        {
            "id": "length",
            "usage": {"cost": "0.000000001", "is_byok": False},
            "choices": [{"finish_reason": "length", "message": {"content": '{"domain":'}}],
        },
        {
            "id": "repair",
            "usage": {"cost": "0.000000001", "is_byok": False},
            "choices": [{"finish_reason": "stop", "message": {"content": content}}],
        },
    ]
    create = Mock(side_effect=[SimpleNamespace(model_dump=lambda r=r: r) for r in responses])
    monkeypatch.setattr(
        client.client,
        "with_options",
        lambda **kw: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    with SQLiteStore(tmp_path / "queue.sqlite3") as db:
        db.enqueue("abcdefghijk")
        claim = db.claim("fetch", status="pending")
        assert claim is not None
        db.checkpoint_fetch(
            claim,
            {"transcript_sha256": "fixture", "transcript_status": "ready"},
            [{"cue_index": 0, "start_sec": 1, "end_sec": 2, "text": "Fixture text."}],
        )
        ledger = OperationLedger(db)
        ledger.configure("archive", 100_000)
        claim = db.claim("quick", status="fetched")
        assert claim is not None
        quick_step(
            db,
            ledger,
            client,
            claim,
            Tariff("fixture", "fixture", 1, 1, 1),
            AnnotationSettings(max_chars=400),
        )
        assert db.get("abcdefghijk")["status"] == "quick_done"
        assert ledger.totals("archive")["spent"] == 2
    assert create.call_count == 2
    assert [c.kwargs["max_tokens"] for c in create.call_args_list] == [300, 600]
    assert all(c.kwargs["model"] == "fixture" for c in create.call_args_list)
