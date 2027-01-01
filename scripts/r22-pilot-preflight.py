"""Offline dry worker preflight. Run only inside the documented isolated container."""

import json
import os
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path


def main():
    # The runner has a read-only root, loopback only, and no host mounts.
    with tempfile.TemporaryDirectory(prefix="kf-r22-") as work:
        root = Path(work)
        config = root / "config.local"
        config.mkdir()
        plan = config / "personal.json"
        plan.write_text(
            json.dumps(
                {
                    "collect": False,
                    "prices": {},
                    "archive_budget_usd": "0",
                    "monthly_budget_usd": "0",
                    "delivery": False,
                    "backup": False,
                    "poll_seconds": 1,
                    "steps_per_pass": 1,
                }
            ),
            encoding="utf-8",
        )
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(root),
            "KNOWLEDGE_FACTORY_HOME": str(root),
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        # The child has a strict environment allowlist. No API credentials/config copied.
        with subprocess.Popen(
            ["kf", "run", "--service", "--plan", str(plan)],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            try:
                time.sleep(20)
                assert process.poll() is None, "service exited during short smoke"
            finally:
                if process.poll() is None:
                    process.terminate()
                try:
                    output, _ = process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                    raise RuntimeError("service failed to stop after SIGTERM") from None
        cycles = []
        for line in output.splitlines():
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and "issue" in item and "delivery" in item:
                cycles.append(item)
        assert len(cycles) >= 2, "fewer than two worker cycles"
        assert all(item["delivery"] == "disabled" for item in cycles)
        state = root / "data" / "state" / "queue.sqlite3"
        assert state.is_file()
        with sqlite3.connect(f"{state.as_uri()}?mode=ro", uri=True) as db:
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            counts = {
                name: db.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                for name in ("operations", "queue")
            }
            assert counts == {"operations": 0, "queue": 0}
        print(
            json.dumps(
                {
                    "status": "R22_SHORT_DRY_WORKER_PASS",
                    "cycles": len(cycles),
                    "elapsed_seconds_min": 20,
                    "provider_operations": 0,
                    "queued_sources": 0,
                    "continuous_24h_verified": False,
                },
                sort_keys=True,
            )
        )


if __name__ == "__main__":
    main()
