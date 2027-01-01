"""R24: cluster selection plus worker Delta on real repository text, offline.

Source text is verbatim from owner-authorized repository documentation. Cue IDs,
times, embedding vectors, model payloads and receipts are scripted fixtures.
HDBSCAN, wave creation, SQLite, worker dispatch and evidence checks are real.
"""

import json
from collections import Counter
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

from test_evidence_extract import _card

from knowledge_factory.core.config import AppSettings
from knowledge_factory.core.llm import LlmClient
from knowledge_factory.core.operations import OperationLedger, request_fingerprint
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.pipeline.digest import _cards
from knowledge_factory.pipeline.evidence import ALGORITHM
from knowledge_factory.pipeline.extract import EXTRACT_VERSION, MAX_FRAGMENT_BYTES
from knowledge_factory.pipeline.worker import PersonalPlan, run_cycle

IDS = tuple(f"r24{i:08d}" for i in range(6))
TEXTS = (
    "Неизвестный результат не отправляй повторно.",
    (
        "После восстановления старой копии не перепосылать внешние действия за утраченный интервал "
        "без сверки."
    ),
    "Не удаляйте строки и не переотправляйте запрос.",
    "Отделить тренировочные примеры от отложенного сравнения.",
    "Не задавать без оснований «научный» проходной балл.",
    (
        "Эталон реальных причинных утверждений и качество извлечения внешней модели пока без "
        "числителей и знаменателей."
    ),
)
# Two separated tight groups on opposite sides of the unit circle.
# embed_step performs L2 normalization before the real HDBSCAN run.
VECTORS = ([1, -0.02], [1, 0], [1, 0.02], [-1, -0.02], [-1, 0], [-1, 0.02])
MODELS = {stage: f"fixture-r24-{stage}" for stage in ("quick", "embedding", "extract", "delta")}
STRUCTURES = (
    "Holding ambiguous submissions until independent reconciliation prevents duplicate requests.",
    "Separating independent evidence from assumptions prevents unsupported quality claims.",
)


def _revision(index):
    return f"fixture-r24:v1:{IDS[index]}"


def _start(index):
    return 10.5 + 10 * index


def _mechanism_id(index):
    version = request_fingerprint(
        [EXTRACT_VERSION, MODELS["extract"], ALGORITHM, MAX_FRAGMENT_BYTES]
    )
    return request_fingerprint([IDS[index], _revision(index), version, STRUCTURES[index // 3]])


def _fetch_fixture(db, index):
    db.enqueue(IDS[index])
    claim = db.claim("r24-imported-cues", status="pending", video_id=IDS[index])
    assert claim is not None
    db.checkpoint_fetch(
        claim,
        {"transcript_sha256": _revision(index), "transcript_status": "ready"},
        [
            {
                "cue_index": 0,
                "start_sec": _start(index),
                "end_sec": _start(index) + 4,
                "text": TEXTS[index],
            }
        ],
    )


def _transport(monkeypatch, settings):
    client = LlmClient(settings)
    client._throttle = lambda: None
    calls = []
    observed_context = {}

    def reply(stage, index, **output):
        calls.append((stage, index))
        payload = {
            "id": f"synthetic-r24-{stage}-{len(calls)}",
            "usage": {"cost": "0.000000001", "is_byok": False},
            **output,
        }
        return SimpleNamespace(model_dump=lambda: payload)

    def embedding(**params):
        assert params["model"] == MODELS["embedding"]
        index = TEXTS.index(params["input"])
        return reply("embedding", index, data=[{"embedding": VECTORS[index]}])

    def chat(**params):
        stage = params["model"].removeprefix("fixture-r24-")
        assert stage in ("quick", "extract", "delta")
        body = json.loads(params["messages"][-1]["content"])
        if stage == "quick":
            index = TEXTS.index(body[0])
            answer = {
                "annotation": "Use a checked source for decisions.",
                "domain": "other",
                "tags": ["fixture"],
                "relevance": 3,
                "quality": "medium",
            }
        elif stage == "extract":
            timestamp, quote = body[0]
            index = TEXTS.index(quote)
            card = _card(quote, timestamp=timestamp, statement=STRUCTURES[index // 3])
            if index < 3:
                card["mechanism"] = "Retry fencing"
                card["preconditions"] = ["An external operation has an uncertain outcome"]
                card["failure_modes"] = ["Repeating before reconciliation"]
            else:
                card["mechanism"] = "Independent evaluation"
                card["preconditions"] = ["A quality claim requires evidence"]
                card["failure_modes"] = ["Treating an assumption as measured quality"]
            answer = {"mechanisms": [card]}
        else:
            timestamp, quote = body["cues"][0]
            index = TEXTS.index(quote)
            context_ids = [item["id"] for item in body["mechanisms"]]
            observed_context[index] = context_ids
            # Deliberately target the other cluster's valid existing mechanism for A2.
            # The quote itself remains valid, making the cross-cluster fence decisive.
            representative = 4 if index == 2 else (1 if index < 3 else 4)
            answer = {
                "decisions": [
                    {
                        "kind": "new_evidence",
                        "mechanism_id": _mechanism_id(representative),
                        "relation": "refinement",
                        "context": (
                            "Reconcile the uncertain result before repeating the request."
                            if index < 3
                            else "Independent evidence is needed before claiming measured quality."
                        ),
                        "quote": {"text": quote, "timestamp": timestamp},
                    }
                ]
            }
        return reply(
            stage,
            index,
            choices=[{"finish_reason": "stop", "message": {"content": json.dumps(answer)}}],
        )

    chat_endpoint = Mock(side_effect=chat)
    embed_endpoint = Mock(side_effect=embedding)

    def options(**kwargs):
        assert kwargs == {"max_retries": 0}
        return SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=chat_endpoint)),
            embeddings=SimpleNamespace(create=embed_endpoint),
        )

    monkeypatch.setattr(client.client, "with_options", options)
    return client, calls, observed_context


def _assert_sources(db):
    cards = _cards(db)
    by_mechanism = {card.id: card for card in cards}
    assert set(by_mechanism) == {_mechanism_id(1), _mechanism_id(4)}
    assert {s.video_id for s in by_mechanism[_mechanism_id(1)].sources} == {IDS[0], IDS[1]}
    assert {s.video_id for s in by_mechanism[_mechanism_id(4)].sources} == {
        IDS[3],
        IDS[4],
        IDS[5],
    }
    for card in cards:
        for source in card.sources:
            index = IDS.index(source.video_id)
            assert source.text.rstrip(".") == TEXTS[index].rstrip(".")
            assert source.start == _start(index)
            assert source.end == _start(index) + 4
    assert db.get(IDS[2])["status"] == "failed"
    assert db.get(IDS[2])["last_error"] == "parse_error"
    assert all(db.get(IDS[index])["status"] == "extracted" for index in (0, 1, 3, 4, 5))
    assert db.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert db.connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_real_hdbscan_dispatches_same_cluster_delta_and_rejects_foreign_target(
    tmp_path, monkeypatch
):
    settings = AppSettings(OPENROUTER_API_KEY="synthetic")
    plan = PersonalPlan.model_validate_json(
        json.dumps(
            {
                "collect": False,
                "delivery": False,
                "archive_budget_usd": "1",
                "embedding_dimensions": 2,
                "minimum_cluster_size": 3,
                "steps_per_pass": 6,
                "prices": {
                    stage: {
                        "model": model,
                        "tariff_version": "synthetic-r24",
                        "input_usd": "0.10",
                        "output_usd": "0.10",
                    }
                    for stage, model in MODELS.items()
                },
            }
        )
    )
    client, calls, observed_context = _transport(monkeypatch, settings)
    path = tmp_path / "queue.sqlite3"
    now = datetime.now(UTC)
    with SQLiteStore(path) as db:
        for index in range(len(IDS)):
            _fetch_fixture(db, index)
        result = run_cycle(
            db, settings, plan, client=client, delivery=None, profile=None, limit=6, now=now
        )
        assert result["delivery"] == "disabled"
        assert db.connection.execute("SELECT COUNT(*) FROM cluster_runs").fetchone()[0] == 1
        members = db.connection.execute(
            "SELECT video_id,representative_id,noise FROM cluster_members ORDER BY video_id"
        ).fetchall()
        assert [tuple(row) for row in members] == [
            (video_id, IDS[1 if index < 3 else 4], 0) for index, video_id in enumerate(IDS)
        ]
        assert observed_context == {
            0: [_mechanism_id(1)],
            2: [_mechanism_id(1)],
            3: [_mechanism_id(4)],
            5: [_mechanism_id(4)],
        }
        assert Counter(stage for stage, _ in calls) == {
            "quick": 6,
            "embedding": 6,
            "extract": 2,
            "delta": 4,
        }
        assert {index for stage, index in calls if stage == "extract"} == {1, 4}
        assert db.connection.execute("SELECT COUNT(*) FROM document_embeddings").fetchone()[0] == 6
        assert db.connection.execute("SELECT COUNT(*) FROM evidence_proofs").fetchone()[0] == 5
        _assert_sources(db)
        assert OperationLedger(db).totals("archive") == {
            "spent": 18,
            "reserved": 0,
            "ordinary": 18,
        }

    # Reopening the queue and rerunning the same real worker cycle must not bill or resend.
    with SQLiteStore(path) as db:
        result = run_cycle(
            db, settings, plan, client=client, delivery=None, profile=None, limit=6, now=now
        )
        assert result["delivery"] == "disabled"
        _assert_sources(db)
        assert db.connection.execute("SELECT COUNT(*) FROM cluster_runs").fetchone()[0] == 1
        assert db.connection.execute("SELECT COUNT(*) FROM evidence_proofs").fetchone()[0] == 5
        assert OperationLedger(db).totals("archive") == {
            "spent": 18,
            "reserved": 0,
            "ordinary": 18,
        }
    assert len(calls) == 18
    client.client.close()
