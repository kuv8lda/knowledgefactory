"""Known clusters, immutable source times and the durable embedding cache."""

from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from knowledge_factory.core.config import AppSettings
from knowledge_factory.core.llm import LlmClient
from knowledge_factory.core.operations import OperationBlockedError, OperationLedger, Tariff
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.pipeline.quick import QUICK_VERSION, TEXT_VERSION, cue_text_hash
from knowledge_factory.pipeline.semantic import (
    cluster_vectors,
    cluster_wave,
    embed_step,
    exact_sources,
)
from knowledge_factory.pipeline.waves import freeze_wave


def test_real_hdbscan_centers_and_noise_are_stable():
    vectors = {
        "a": [0, 0.001],
        "b": [0.01, 0.001],
        "c": [0.02, 0.001],
        "d": [1, 1],
        "e": [1.01, 1],
        "f": [1.02, 1],
        "noise": [20, 20],
    }
    clusters = cluster_vectors(vectors, 2, min_size=3)
    observed = {member.video_id: member for member in clusters}
    assert {observed[v].representative_id for v in "abc"} == {"b"}
    assert {observed[v].representative_id for v in "def"} == {"e"}
    assert observed["noise"].noise
    assert observed["noise"].representative_id == "noise"
    assert cluster_vectors(dict(reversed(list(vectors.items()))), 2, min_size=3) == clusters


@pytest.mark.parametrize("bad", [[float("nan"), 1], [1], [0, 0], [1, float("inf")], ["1", "2"]])
def test_invalid_vector_is_not_clustered(bad):
    with pytest.raises(ValueError, match="embedding"):
        cluster_vectors({"bad": bad}, 2)


def _quick_source(db, video_id, text, start):
    db.enqueue(video_id)
    claim = db.claim("fetch", status="pending", video_id=video_id)
    assert claim is not None
    db.checkpoint_fetch(
        claim,
        {"transcript_sha256": f"fixture-vtt-{start}", "transcript_status": "ready"},
        [{"cue_index": 0, "start_sec": start, "end_sec": start + 1, "text": text}],
    )
    claim = db.claim("quick", status="fetched", video_id=video_id)
    assert claim is not None
    db.checkpoint(
        claim,
        "quick_done",
        {
            "quick": {
                "text_sha256": cue_text_hash(text),
                "version": QUICK_VERSION,
                "text_version": TEXT_VERSION,
                "domain": "other",
                "relevance": 3,
            }
        },
    )


def test_full_text_chunks_are_reused_and_cluster_history_is_immutable(tmp_path, monkeypatch):
    path = tmp_path / "queue.sqlite3"
    client = LlmClient(AppSettings(OPENROUTER_API_KEY="synthetic"))
    client._throttle = lambda: None
    sent = []

    def api_request(**params):
        sent.append(params["input"])
        return SimpleNamespace(
            model_dump=lambda: {
                "id": f"synthetic-embed-{len(sent)}",
                "usage": {"cost": "0.000000001", "is_byok": False},
                "data": [{"embedding": [1.0, 2.0]}],
            }
        )

    endpoint = Mock(side_effect=api_request)
    monkeypatch.setattr(
        client.client,
        "with_options",
        lambda **kw: SimpleNamespace(embeddings=SimpleNamespace(create=endpoint)),
    )
    tariff = Tariff("fixture-v1", "fixture", 1, 0, 1)
    a, b, c = "abcdefghijk", "lmnopqrstuv", "wxyzABCDEFG"
    text = "h" * 6000 + "m" * 6000 + "tail"
    with SQLiteStore(path) as db:
        ledger = OperationLedger(db)
        ledger.configure("archive", 50_000)
        _quick_source(db, a, text, 1)
        _quick_source(db, b, text, 9)
        assert freeze_wave(db, "first", seed="s").selected == (a,)
        with pytest.raises(OperationBlockedError):
            cluster_wave(db, "first", tariff.model, 2)
        claim = db.claim("embed", status="quick_done", video_id=a)
        assert claim is not None
        embed_step(db, ledger, client, claim, tariff, 2)
        assert "".join(sent) == text
        assert len(sent) == 3
        first_run = cluster_wave(db, "first", tariff.model, 2)

    with SQLiteStore(path) as db:
        ledger = OperationLedger(db)
        claim = db.claim("alias", status="quick_done", video_id=b)
        assert claim is not None
        embed_step(db, ledger, client, claim, tariff, 2)
        assert exact_sources(db, cue_text_hash(text)) == (a, b)
        assert [db.load_cues(video_id)[0]["start_sec"] for video_id in (a, b)] == [1, 9]
        assert ledger.totals("archive")["spent"] == 3
        assert db.connection.execute("SELECT count(*) FROM document_embeddings").fetchone()[0] == 1
        _quick_source(db, c, "new full text", 4)
        assert freeze_wave(db, "new", seed="s").selected == (c,)
        assert cluster_wave(db, "first", tariff.model, 2) == first_run
        assert endpoint.call_count == 3
        row = db.connection.execute(
            "SELECT vector FROM document_embeddings WHERE model=?", (tariff.model,)
        ).fetchone()
        assert np.isclose(np.linalg.norm(np.frombuffer(row["vector"], dtype="<f4")), 1.0)
        with pytest.raises(OperationBlockedError):
            cluster_wave(db, "first", "different-model", 2)
