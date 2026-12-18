"""Exercise the installed CLI in a disposable, offline Linux container."""

from __future__ import annotations

import json
import os
import resource
import select
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path


def sample_request() -> dict[str, object]:
    return {
        "question": "How does a second check affect detection of errors?",
        "purpose": "Offline demonstration with invented sources",
        "kind": "comparison",
        "deadline": int(time.time()) + 86400,
        "budget_nanos": 0,
        "query_version": "demo-v1",
        "queries": ["independent check"],
        "topics": ["checks"],
        "sources": [
            {
                "id": key,
                "url": f"https://example.org/{key}",
                "title": f"Fictional source {key}",
                "kind": "primary",
                "access": "full",
                "section": "Results",
                "text": text,
                "quote": text,
                "topic": "checks",
                "limitation": "Synthetic example only",
                "stance": stance,
                "line": key,
            }
            for key, text, stance in (
                ("a", "A second check detected the discrepancy.", "supports"),
                ("b", "Both checks overlooked the discrepancy.", "contradicts"),
            )
        ],
    }


def check(condition: object, message: str) -> None:
    if not condition:
        raise SystemExit(message)


def exercise(home: Path) -> None:
    executable = Path(sys.executable).with_name("kf")
    env = {
        "KNOWLEDGE_FACTORY_HOME": str(home),
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
        "TMPDIR": tempfile.gettempdir(),
        "PYTHONDONTWRITEBYTECODE": "1",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
    }

    def cli(*args: str, code: int = 0) -> str:
        result = subprocess.run(
            [executable, *args], env=env, capture_output=True, text=True, timeout=60, check=False
        )
        check(result.returncode == code, f"Unexpected exit for kf {args[0]}: {result.returncode}")
        return result.stdout.strip()

    report = json.loads(cli("doctor"))
    check(report["ffmpeg_present"] and not home.exists(), "Unexpected initial state")
    private = home / "config.local"
    private.mkdir(mode=0o700, parents=True)
    (private / "personal.json").write_text(
        json.dumps({"collect": False, "delivery": False, "prices": {}, "poll_seconds": 120})
    )
    request = private / "demo.json"
    request.write_text(json.dumps(sample_request()))
    ident = json.loads(cli("research", "submit", str(request)))
    check(json.loads(cli("research", "submit", str(request))) == ident, "Duplicate request")
    with subprocess.Popen(
        [executable, "run", "--service"], env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as worker:
        try:
            stream = worker.stdout
            if stream is None or not select.select([stream], [], [], 60)[0]:
                raise SystemExit("Worker failed to emit a checkpoint")
            check(json.loads(stream.readline())["delivery"] == "disabled", "Delivery enabled")
            cli("run", code=1)
            check(worker.poll() is None, "Worker exited before interruption")
        finally:
            worker.kill()
            worker.wait(timeout=10)
    state = json.loads(cli("research", "show", ident))
    check(state["queue_status"] == "queued" and len(state["sources"]) == 1, "Lost checkpoint")
    check(json.loads(cli("run"))["delivery"] == "disabled", "Delivery enabled after restart")
    state = json.loads(cli("research", "show", ident))
    check(
        state["status"] == "completed"
        and state["spent_nanos"] == 0
        and [row["id"] for row in state["sources"]] == ["a", "b"]
        and "competing_accounts" in state["knowledge_gaps"][0]["labels"],
        "Invalid local research result",
    )
    check(not cli("monitor", "--once"), "Unexpected monitor alert")
    check(json.loads(cli("queue-status", "--json"))["total"] == 0, "Unexpected video intake")
    backup = home / "snapshot"
    original = json.loads(cli("backup", str(backup)))
    restored = home / "restored"
    check(json.loads(cli("restore", str(backup), str(restored))) == original, "Backup mismatch")
    check(not original["counts"]["operations"], "Unexpected provider activity")
    with closing(
        sqlite3.connect((restored / "queue.sqlite3").as_uri() + "?mode=ro", uri=True)
    ) as db:
        check(db.execute("SELECT count(*) FROM restore_fence").fetchone()[0] == 1, "Missing fence")
    check((private / "research.sqlite3").stat().st_mode & 0o077 == 0, "Unsafe research file mode")
    print(
        json.dumps(
            {
                "smoke": "ok",
                "sources_before_kill": 1,
                "sources_after_restart": 2,
                "provider_operations": 0,
                "queue_restore_fenced": True,
                "max_child_rss_kib": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
            }
        )
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--example"]:
        print(json.dumps(sample_request(), indent=2))
    else:
        check(not sys.argv[1:] and sys.flags.optimize == 0, "Unexpected invocation")
        check({p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}, "Use --network=none")
        os.umask(0o077)
        with tempfile.TemporaryDirectory(prefix="kf-smoke-") as directory:
            exercise(Path(directory) / "home")
