"""Budget and uncertain-submission contracts for measured embeddings."""

import importlib
from decimal import Decimal

import pytest

from knowledge_factory.core.sqlite_store import SQLiteStore


def api():
    return importlib.import_module("knowledge_factory.measurement_embeddings")


def queue(tmp_path, text="words"):
    path = tmp_path / "queue.sqlite3"
    with SQLiteStore(path) as store:
        store.enqueue("abcdefghijk")
        claim = store.claim("test")
        store.checkpoint_fetch(
            claim,
            {"transcript_sha256": "revision", "transcript_status": "ready"},
            [{"cue_index": 0, "start_sec": 0, "end_sec": 2, "text": text}],
        )
    return path


def test_budget_is_reserved_before_call_and_uncertain_is_not_repeated(tmp_path):
    m = api()
    source = queue(tmp_path)
    output = tmp_path / "embedding"
    calls = []

    def uncertain(text):
        calls.append(text)
        raise TimeoutError("do not expose private response")

    with pytest.raises(RuntimeError, match="unknown"):
        m.measure_embeddings(
            source, output, embed=uncertain, sample_ids=["abcdefghijk"], price=Decimal("0.02")
        )
    with pytest.raises(RuntimeError, match="unknown"):
        m.measure_embeddings(
            source, output, embed=uncertain, sample_ids=["abcdefghijk"], price=Decimal("0.02")
        )
    assert len(calls) == 1


def test_budget_refuses_before_external_call(tmp_path):
    m = api()
    source = queue(tmp_path)
    with pytest.raises(ValueError, match="budget"):
        m.measure_embeddings(
            source,
            tmp_path / "embedding",
            embed=lambda _: pytest.fail("must not call"),
            sample_ids=["abcdefghijk"],
            price=Decimal("0.02"),
            budget=Decimal("0"),
        )


def test_success_reuses_receipt_and_preserves_real_provenance(tmp_path):
    import numpy as np

    m = api()
    source = queue(tmp_path, "English и русский " * 600)
    calls = []

    def success(text):
        calls.append(text)
        assert len(text.encode()) <= 6000
        return {
            "data": [{"embedding": [1.0, 2.0, 3.0]}],
            "usage": {"prompt_tokens": 20, "cost": 0.0000004},
        }

    output = tmp_path / "embedding"
    result = m.measure_embeddings(
        source, output, embed=success, sample_ids=["abcdefghijk"], price=Decimal("0.02")
    )
    assert result["videos"] == 1
    assert result["chunks"] == len(calls) > 1
    count = len(calls)
    assert result["provider_reported_cost_usd"] is not None
    assert (
        m.measure_embeddings(
            source, output, embed=success, sample_ids=["abcdefghijk"], price=Decimal("0.02")
        )["videos"]
        == 1
    )
    assert len(calls) == count
    vectors = np.load(output / "vectors.npy", allow_pickle=False)
    assert vectors.shape == (1, 3)
    assert np.isfinite(vectors).all()


def test_foreign_queue_is_rejected_before_post(tmp_path):
    m = api()
    source = queue(tmp_path)
    with pytest.raises(ValueError, match="sample"):
        m.measure_embeddings(
            source,
            tmp_path / "embedding",
            sample_ids=["ABCDEFGHIJK"],
            embed=lambda _: pytest.fail("must not call"),
            price=Decimal("0.02"),
        )


@pytest.mark.parametrize("uncertain", [False, True])
def test_new_output_cannot_reset_source_authorization(tmp_path, uncertain):
    m = api()
    source = queue(tmp_path)
    calls = []

    def embed(text):
        calls.append(text)
        if uncertain:
            raise TimeoutError("uncertain submission")
        return {
            "data": [{"embedding": [1.0, 2.0]}],
            "usage": {"prompt_tokens": 2, "cost": 0.00000004},
        }

    kwargs = {"sample_ids": ["abcdefghijk"], "embed": embed, "price": Decimal("0.02")}
    if uncertain:
        with pytest.raises(RuntimeError, match="unknown"):
            m.measure_embeddings(source, tmp_path / "first", **kwargs)
    else:
        m.measure_embeddings(source, tmp_path / "first", **kwargs)
    with pytest.raises(ValueError, match=r"authorization.*output"):
        m.measure_embeddings(source, tmp_path / "second", **kwargs)
    assert len(calls) == 1


def test_source_authorization_lock_is_shared_across_outputs(tmp_path):
    import fcntl

    m = api()
    source = queue(tmp_path)
    with (source.parent / ".embedding-authorization.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="already running"):
            m.measure_embeddings(
                source,
                tmp_path / "second",
                sample_ids=["abcdefghijk"],
                embed=lambda _: pytest.fail("must not call"),
                price=Decimal("0.02"),
            )


def test_embedding_cli_uses_verified_sample_and_runtime_client(tmp_path, monkeypatch, capsys):
    import json
    import sys

    from knowledge_factory.core import llm

    m = api()
    source = queue(tmp_path)
    pricing = tmp_path / "pricing.json"
    pricing.write_text(json.dumps({"data": [{"id": m.MODEL, "pricing": {"prompt": "0.00000002"}}]}))

    class FakeClient:
        def __init__(self, settings):
            self.client = self

        def embed(self, text, *, model):
            assert model == m.MODEL
            return {
                "data": [{"embedding": [1, 2]}],
                "usage": {"prompt_tokens": 2, "cost": 0.00000004},
            }

        def close(self):
            pass

    monkeypatch.setattr(llm, "LlmClient", FakeClient)
    monkeypatch.setattr(m, "verify_sample", lambda *args: ["abcdefghijk"])
    output = tmp_path / "embedding"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "measurement_embeddings",
            "--live",
            "--queue",
            str(source),
            "--output",
            str(output),
            "--pricing-snapshot",
            str(pricing),
            "--sample",
            "unused",
            "--manifest",
            "unused",
            "--report",
            "unused",
        ],
    )
    assert m.main() == 0
    result = json.loads((output / "embedding-summary.json").read_text())
    assert result["videos"] == 1
    assert "abcdefghijk" not in capsys.readouterr().out


def test_embed_transport_disables_hidden_sdk_retries():
    from knowledge_factory.core.llm import LlmClient

    calls = []

    class Client:
        @property
        def embeddings(self):
            return self

        def with_options(self, **kwargs):
            assert kwargs["max_retries"] == 0
            return self

        def create(self, **kwargs):
            calls.append(kwargs)
            return self

        def model_dump(self):
            return {"data": []}

    client = object.__new__(LlmClient)
    client.client = Client()
    client._rpm_limit = 0
    assert client.embed("hello", model="openai/text-embedding-3-small") == {"data": []}
    assert len(calls) == 1
