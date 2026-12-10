# Sprint 0: SQLite queue foundation — TDD evidence

Date: 2026-12-10. Persistence foundation only; runtime integration is pending.
Journeys were derived from the approved queue requirements during this TDD run.
Related evidence: [manifest](sprint-0-manifest.tdd.md).

## User journey and test specification

A sequential worker resumes persisted work after reopening the database, leases
one step, checkpoints and releases immediately, rejects stale writers, and never
blindly resubmits uncertain external requests.

All targets below are in `tests/unit/test_sqlite_store.py`.

| Guarantee | Test target | Type |
|---|---|---|
| Five tables and persisted checkpoint survive reopen; enqueue is idempotent | `test_five_tables_and_reopen_preserve_work` | SQLite integration |
| Checkpoint releases one-step lease; fencing rejects older claims | `test_checkpoint_releases_lease_after_one_step` | SQLite integration |
| Expired claims cannot write even with reused owner name | `test_expired_claim_cannot_write_even_with_same_owner` | SQLite integration |
| Prepared/submitted/in-progress/unknown requests are not ordinarily claimed | `test_uncertain_external_submission_is_not_claimed` | SQLite integration |
| Retry delay and cap survive reenqueue | `test_retry_delay_cap_and_reenqueue_do_not_reset_work` | SQLite integration |
| Active lease blocks every other item | `test_active_lease_blocks_other_items` | SQLite integration |
| Unsupported schema version is preserved and rejected | `test_unknown_schema_version_is_not_overwritten` | SQLite integration |
| Cue timing constraints and evidence revision foreign keys are enforced | `test_cue_revision_foreign_key_and_timing_constraints` | SQLite integration |
| Clock is sampled after lock acquisition, detecting expiry during waiting | `test_lease_clock_is_sampled_after_write_lock` | Threaded SQLite integration |
| Transient WAL busy is retried | `test_transient_wal_busy_is_retried` | Fault injection |
| Concurrent fresh opens initialize one database safely | `test_concurrent_fresh_initialization` | Threaded SQLite integration |

## Environment and commands

All acceptance runs: `kf-sprint0-tests:local`, Python 3.13.17,
`--memory=2g --cpus=1 --memory-swap=6g --network=none`. Only source, tests and
`pyproject.toml` mounted. No real LLM/Batch/Whisper calls.

Commands inside the constrained Docker container:

```text
python -m pytest tests/unit/test_sqlite_store.py -q -p no:cacheprovider --tb=short
python -m pytest tests/unit/test_sqlite_store.py -q -p no:cacheprovider --tb=short -k 'clock or wal or concurrent'
ruff check --no-cache src/knowledge_factory/core/sqlite_store.py tests/unit/test_sqlite_store.py
ruff format --check --no-cache src/knowledge_factory/core/sqlite_store.py tests/unit/test_sqlite_store.py
COVERAGE_FILE=/tmp/kf-coverage python -m pytest tests/unit -q -p no:cacheprovider --cov=knowledge_factory.core.sqlite_store --cov-report=term-missing --cov-fail-under=80
mypy --cache-dir=/tmp/mypy-cache --follow-imports=silent src/knowledge_factory/core/sqlite_store.py
```

## RED / GREEN evidence

- Initial valid RED: **11 failed in 0.15s**, missing module. Checkpoint: `5b4f97b`.
- Initial implementation passed **80 tests**, but review found two blockers:
  time sampled before acquiring write-lock, and busy during concurrent WAL setup.
  That result was not accepted as final GREEN.
- Race RED: **4 failed, 1 passed, 11 deselected in 0.28s**. Claim used lease_until
  110 instead of 210; checkpoint/retry accepted leases expiring during lock wait;
  injected WAL busy aborted initialization. Checkpoint: `0bdef8c`.
- Fix: sample omitted `now` after `BEGIN IMMEDIATE`; preserve explicit test time.
  WAL setup gets at most four attempts for BUSY/LOCKED only, with
  0.05/0.10/0.20-second backoff in addition to SQLite's connection timeout.
- Same race target GREEN: **5 passed, 11 deselected in 0.30s**.
- Full unit suite: **85 passed in 3.34s**; SQLiteStore coverage **92.56%**.
- Ruff: **All checks passed!** Format: **2 files already formatted**.
- Mypy: **Success: no issues found in 1 source file**.
- Ruff fixed one import-order issue and formatted the test before final validation.

An intermediate test syntax error was corrected before recording valid RED.
Earlier stale-claim exception ordering and a mypy Row cast were also corrected.

## Review and remaining scope

Repeat independent Python review found no CRITICAL/HIGH correctness defects.
Its constrained Docker run passed **16 tests in 0.75s** and mypy passed for both
scoped source and test files. The review's worktree retained the older import
order and reported I001; the working-tree Ruff fix and subsequent clean lint
above already resolve that warning. Black/pylint were unavailable to the reviewer;
project acceptance uses Ruff, which passed.

The queue is not yet used by `_iter_videos_for_run`. Cue writes/checkpoints are
not yet exposed as an atomic ingest API. The schema alone does not implement
cue-preserving fetch, extraction, watermarks, batch transport, backup or ops.
JSONL is unchanged; no legacy data was imported or deleted. A lease fences saved
writes, not execution of an expired worker or external effects. External calls
must stay outside transactions. No push, PR, manifest publication or VPS changes.
