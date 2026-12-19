"""A to G through the installed CLI boundaries using only synthetic offline transports."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

from test_delivery import encoded as encoded
from test_evidence_extract import _card

from knowledge_factory import __main__ as cli
from knowledge_factory.core import config, paths
from knowledge_factory.core.llm import LlmClient
from knowledge_factory.core.sqlite_store import SQLiteStore
from knowledge_factory.ingest import youtube
from knowledge_factory.ops.backup import create_backup, restore_backup
from knowledge_factory.pipeline import delivery, semantic, worker
from knowledge_factory.pipeline.delivery import AudioReply, DeliveryWorker

IDS = {name: f"v{i:010d}" for i, name in enumerate(("A", "A2", "B", "C", "D", "E", "F", "G"))}
A = "An unchecked estimate formula spreads an error to every row copying it."
B = "In a different shift, copying the unchecked estimate formula repeated the same error."
C = "The estimate grows when a separate levy is added to the reused subtotal."
D = "A recap restates how an unchecked estimate formula spreads mistakes."
E = "Feedback is delayed when a training signal stays below a measurable threshold."
G = "Ambiguous phrase occurs in more than one place without a clear origin."
VOICE = "synthetic-voice"
TARGET = "-100123456"


def _configure(tmp_path, monkeypatch, encoded):
    monkeypatch.setenv("KNOWLEDGE_FACTORY_HOME", str(tmp_path))
    paths.project_root.cache_clear()
    plan_dir = tmp_path / "config.local"
    plan_dir.mkdir()
    plan_path = plan_dir / "personal.json"
    plan_path.write_text(
        json.dumps(
            {
                "collect": True,
                "archive_budget_usd": "1.00",
                "monthly_budget_usd": "1.00",
                "daily_reserve_usd": "0.01",
                "embedding_dimensions": 2,
                "steps_per_pass": 40,
                "delivery": True,
                "tts_voice": VOICE,
                "telegraph_token": "fixture-page-key",
                "prices": {
                    stage: {
                        "model": f"fixture-{stage}",
                        "tariff_version": "test-1",
                        "input_usd": "0.10",
                        "output_usd": "0" if stage == "tts" else "0.10",
                    }
                    for stage in ("quick", "embedding", "extract", "delta", "tts")
                },
            }
        )
    )
    from datetime import UTC, datetime

    (plan_dir / "attention.json").write_text(
        json.dumps(
            {
                "updated_on": datetime.now(UTC).date().isoformat(),
                "goals": [
                    {"domain": "finance", "goal": f"PRIVATE_FIXTURE_GOAL_{i}"} for i in range(3)
                ],
            }
        )
    )
    settings = config.AppSettings(
        OPENROUTER_API_KEY="synthetic", TELEGRAM_BOT_TOKEN="1:fixture", TELEGRAM_CHANNEL_ID=TARGET
    )
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "_setup_logger_if_needed", lambda _settings: None)
    monkeypatch.setattr(config.AppSettings, "load_sources_yaml", lambda self: config.SourcesYaml())
    monkeypatch.setattr(
        youtube,
        "iter_manual_videos",
        lambda _settings: iter(
            [
                youtube.VideoCandidate(f"https://www.youtube.com/watch?v={video}", video, "manual")
                for video in IDS.values()
            ]
        ),
    )
    monkeypatch.setattr(
        youtube,
        "get_video_metadata",
        lambda url, _settings: youtube.VideoMetadata(url, url[-11:], "fixture"),
    )
    scripts = {
        IDS[key]: value
        for key, value in (("A", A), ("A2", A), ("B", B), ("C", C), ("D", D), ("E", E), ("G", G))
    }

    def fetch(url, _settings):
        vid = url[-11:]
        if vid == IDS["F"]:
            return youtube.CuedTranscript("", "vtt", ())
        start = 80.5 if vid == IDS["A2"] else 1.5
        cues = [youtube.TranscriptCue(0, start, start + 5, scripts[vid])]
        if vid == IDS["G"]:
            cues.append(youtube.TranscriptCue(1, 21, 26, scripts[vid]))
        return youtube.CuedTranscript(f"fixture-{vid}", "vtt", tuple(cues))

    monkeypatch.setattr(youtube, "fetch_cued_transcript", fetch)
    monkeypatch.setattr(
        semantic,
        "cluster_vectors",
        lambda vectors, *_args, **_kw: tuple(
            semantic.Membership(
                video,
                IDS["A"] if video in [IDS[key] for key in "ABCD"] else video,
                video in (IDS["E"], IDS["G"]),
            )
            for video in sorted(vectors)
        ),
    )
    client = LlmClient(settings)
    client._throttle = lambda: None
    calls = []

    def reply(stage, output):
        calls.append(stage)
        return SimpleNamespace(
            model_dump=lambda: {
                "id": f"fixture-{stage}-{len(calls)}",
                "usage": {"cost": "0.000000001", "is_byok": False},
                **output,
            }
        )

    def chat(**params):
        stage = params["model"].removeprefix("fixture-")
        body = json.loads(params["messages"][-1]["content"])
        text = json.dumps(body)
        if stage == "quick":
            domain = "fitness" if E in text else "other" if G in text else "finance"
            answer = {
                "annotation": "Check a source before acting.",
                "domain": domain,
                "tags": ["feedback"],
                "relevance": 3,
                "quality": "medium",
            }
        elif stage == "extract":
            if A in text:
                card = _card(A)
                card["domain"] = "finance"
            elif E in text:
                card = _card(
                    E, statement="A signal below a threshold delays feedback from training."
                )
                card["domain"] = "fitness"
            else:
                card = _card(G, timestamp="00:00:00")
            answer = {"mechanisms": [card]}
        else:
            if B in text:
                decision = {
                    "kind": "new_evidence",
                    "mechanism_id": body["mechanisms"][0]["id"],
                    "relation": "example",
                    "context": "The shift reused the formula.",
                    "quote": {"text": B, "timestamp": "00:00:01"},
                }
            elif C in text:
                card = _card(
                    C, statement="A levy increases an estimate when applied to a reused subtotal."
                )
                card["domain"] = "finance"
                decision = {"kind": "new_mechanism", "mechanism": card}
            else:
                decision = {"kind": "NO"}
            answer = {"decisions": [decision]}
        return reply(stage, {"choices": [{"message": {"content": json.dumps(answer)}}]})

    monkeypatch.setattr(
        client.client,
        "with_options",
        lambda **kw: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=chat)),
            embeddings=SimpleNamespace(
                create=lambda **params: reply("embedding", {"data": [{"embedding": [1, 2]}]})
            ),
        ),
    )
    monkeypatch.setattr(worker, "LlmClient", lambda _settings: client)
    wire = Mock(
        synthesize=Mock(return_value=AudioReply("fixture-audio", encoded, 5)),
        create_page=Mock(return_value="https://telegra.ph/Synthetic-Personal"),
        send_audio=Mock(side_effect=TimeoutError("lost synthetic result")),
    )
    route = delivery.SpeechRoute(
        "test-1",
        "fixture-tts",
        100_000_000,
        0,
        unit="unicode_codepoint",
        voice=VOICE,
        speed=None,
        max_input=5000,
        expires_at=4_000_000_000,
    )
    monkeypatch.setattr(delivery, "REVIEWED_SPEECH", route)
    monkeypatch.setattr(worker, "HttpDeliveryTransport", lambda *a, **k: wire)
    return plan_path, wire, calls


def test_a_to_g_cli_repeat_and_fenced_restore(tmp_path, monkeypatch, encoded):
    plan, wire, calls = _configure(tmp_path, monkeypatch, encoded)
    db_path = tmp_path / "data" / "state" / "queue.sqlite3"
    try:
        for _ in range(4):
            assert cli.main(["run", "--plan", str(plan)]) == 0
        assert {stage: calls.count(stage) for stage in set(calls)} == {
            "quick": 6,
            "embedding": 6,
            "extract": 3,
            "delta": 3,
        }
        assert (
            wire.synthesize.call_count
            == wire.create_page.call_count
            == wire.send_audio.call_count
            == 1
        )
        with SQLiteStore(db_path) as db:
            assert db.count() == 8
            assert db.status_summary()["skips"] == {"no_subs": 1}
            assert db.load_cues(IDS["A2"])[0]["start_sec"] == 80.5
            assert db.connection.execute("SELECT count(*) FROM mechanisms").fetchone()[0] == 3
            assert db.connection.execute("SELECT count(*) FROM evidence_proofs").fetchone()[0] == 4
            assert (
                db.connection.execute(
                    "SELECT count(*) FROM evidence_proofs WHERE video_id=?", (IDS["G"],)
                ).fetchone()[0]
                == 0
            )
            row = db.connection.execute("SELECT issue_id,public_json FROM daily_digests").fetchone()
            assert "PRIVATE_FIXTURE_GOAL" not in row["public_json"]
            issue_id = row["issue_id"]
            script = db.connection.execute("SELECT script FROM daily_digests").fetchone()[0]
            assert wire.synthesize.call_args.args[2] == script
            assert "PRIVATE_FIXTURE_GOAL" not in script
        saved = create_backup(db_path, tmp_path / "snapshot")
        restore_root = tmp_path / "restored-home"
        (restore_root / "data").mkdir(parents=True)
        restore_backup(saved.directory, restore_root / "data" / "state")
        audio = restore_root / "data" / "state" / "audio"
        assert (audio / f"{issue_id}.mp3").read_bytes() == encoded
        with SQLiteStore(restore_root / "data" / "state" / "queue.sqlite3") as db:
            DeliveryWorker(db, wire, audio).confirm_audio_message(
                issue_id, TARGET, VOICE, "fixture-tts", 117
            )
        scan = Mock(side_effect=AssertionError("collection while fenced"))
        monkeypatch.setattr(worker, "_scan", scan)
        monkeypatch.setenv("KNOWLEDGE_FACTORY_HOME", str(restore_root))
        paths.project_root.cache_clear()
        assert cli.main(["run", "--plan", str(plan)]) == 0
        scan.assert_not_called()
        assert wire.send_audio.call_count == 1
        with SQLiteStore(restore_root / "data" / "state" / "queue.sqlite3") as db:
            assert (
                db.connection.execute("SELECT message_id FROM delivery_jobs").fetchone()[0] == 117
            )
            assert db.connection.execute("SELECT count(*) FROM daily_digests").fetchone()[0] == 1
            assert db.connection.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        paths.project_root.cache_clear()


def test_doctor_is_local_and_never_prints_the_plan_secret(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("KNOWLEDGE_FACTORY_HOME", str(tmp_path / "absent-home"))
    plan = tmp_path / "plan.json"
    plan.write_text('{"telegraph_token":"PRIVATE_PLAN_SENTINEL"}')
    assert cli.main(["doctor", "--plan", str(plan)]) == 0
    stdout = capsys.readouterr().out
    assert "PRIVATE_PLAN_SENTINEL" not in stdout
    report = json.loads(stdout)
    assert report["plan_present"] and not report["database_present"]
    assert not (tmp_path / "absent-home").exists()
