# Sprint 0: SQLite queue foundation — TDD evidence

Date: 2026-12-10. Foundation plus fetch-only integration; full pipeline integration is pending.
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

At foundation checkpoint `568b39f`, the queue was not yet used by
`_iter_videos_for_run`. The following section records the subsequent fetch-only
integration. Extraction, channel watermarks, batch transport, backup and ops remain
out of scope. No legacy data was imported or deleted. A lease fences saved writes,
not execution of an expired worker or external effects. External calls must stay
outside transactions. No push, PR, manifest publication or VPS changes.

## Fetch-only integration slice (2026-12-10)

Explicit activation: `kf run --fetch-only --limit N`. Ordinary legacy run/test
behavior is not replaced. The new queue branch of `_iter_videos_for_run` enqueues
YouTube IDs without importing legacy processed annotations, claims only pending
fetch work, fetches metadata and timed VTT/SRT outside SQLite transactions, then
atomically saves raw subtitles, revision hash, metadata, cues and fetch status.
It releases the lease and discards transcript objects before yielding. A subsequent
run does not re-fetch rows already checkpointed as fetched.

`fetched` plus payload `transcript_status=ready|no_subs` describes only the fetch
step, not completion of quick/extract. No schema migration was introduced.
Empty successful fetch does not read legacy text or invoke Whisper. Download
failure retries instead of being recorded as missing subtitles. No LLM or
publication is invoked by fetch-only.

New test file: `tests/unit/test_queue_ingest.py`.

| Guarantee | Test target |
|---|---|
| Fresh cue data wins; empty fetch never reuses legacy flat text; resume skips fetch | `test_fresh_fetch_never_reuses_untimed_legacy_file` |
| Fetch errors retry without checkpointing | `test_fetch_exception_is_retried_not_checkpointed` |
| Cues/status update rolls back on invalid cue or expired lease | `test_cue_checkpoint_is_atomic_and_fenced` |
| Raw VTT/SRT and source timing survive fetch | `test_fetch_preserves_raw_and_original_cue_times` |
| Rolling dedup preserves later spoken repetition | `test_rolling_dedup_does_not_remove_later_spoken_repetition` |
| Nonzero download exit is not no_subs | `test_failed_download_is_not_no_subtitles` |
| Fetch-only CLI bypasses legacy pipeline | `test_fetch_only_cli_does_not_invoke_legacy_pipeline` |

All execution remained in the same network-disabled, constrained Docker image.

- RED `e6f0b5a`: focused queue-ingest target **8 failed in 0.28s**, missing APIs.
- Initial focused GREEN: **8 passed in 0.45s**.
- Additional dedup RED `a618921`: `-k rolling`, **1 failed, 1 passed, 8 deselected
  in 0.25s**. Words spoken again after a cue ended were incorrectly removed.
- Fix applies dedup only to temporally overlapping cues.
- Final complete unit command as above: **95 passed in 3.90s**, SQLiteStore
  coverage **92.03%**.
- Mypy over SQLiteStore, YouTube and CLI: **Success: no issues found in 3 source files**.
- Ruff for SQLiteStore and new tests: **All checks passed!**
- Format check for all four touched Python files: **4 files already formatted**.
- Full-file lint of CLI/YouTube remains non-green due to existing lint debt:
  reconstructed pre-task baseline **46 diagnostics**, current **45**; no new
  diagnostic identities. Those pre-existing issues were not broadly rewritten.
- Independent code review approved the fetch-only scope and separately approved
  the final temporal dedup correction. Tester independently reran the original
  eight contracts, but could not add proposed tests due to worktree write isolation.
- Proposed additional exact-revision/reclaimed-lease persistence tests were not
  added or executed; do not count them as coverage.

GREEN integration checkpoint: `5eeaac2`. A temporary index isolated the new
blocks from pre-existing staged and unstaged runtime edits. The isolated snapshot
passed **26 tests in 1.25s** (queue-ingest plus SQLiteStore contracts) in constrained,
network-disabled Docker. Existing staged runtime changes merged back cleanly;
working files were not overwritten. The commit hook additionally included the
updated `.rtt/context.txt` (95 files, generated 2026-12-10 18:15).
At the fetch-only checkpoint, channel watermarks and whole-CLI dry-run cleanup
were still pending; the closure section below records the final agreed scope.

## Channel watermark storage slice (2026-12-10)

Journey: after a local channel inventory is collected, a sequential worker saves
all accepted IDs and its scan outcome together. A crash or invalid inventory must
never leave a completion marker ahead of durable queue contents.

This slice adds store APIs only; it does not connect a scanner or CLI. Existing
`channel_watermarks` columns and schema version 1 are unchanged. The caller must
pass `complete=False` for limited, interrupted, malformed or failed scans and must
supply a local iterable, never network operations inside the write transaction.

| Guarantee | Target in `tests/unit/test_sqlite_store.py` |
|---|---|
| Complete marker and deduplicated queue survive reopen without resetting existing work | `test_channel_scan_checkpoint_survives_reopen` |
| Partial scan queues IDs but preserves prior completion; empty complete scan is valid | `test_incomplete_channel_scan_preserves_complete_marker` |
| Changed fingerprint cannot reuse old completion | `test_changed_fingerprint_invalidates_channel_completion` |
| Invalid ID or interrupted iterator rolls back queue and marker, including after reopen | `test_channel_scan_rolls_back_queue_and_watermark` (four cases) |

- RED checkpoint `ffc5351`: **7 failed, 16 deselected in 0.37s**, missing store APIs.
- Initial store GREEN: **23 passed in 1.01s**. Ruff then found RUF043 in the
  new regex assertion; corrected with a raw string before final verification.
- Independent transaction and Python reviews approved the scoped change. A proposed
  migration blocker was retracted after checking foundation commit `568b39f`, which
  already contains this table in schema version 1.
- Full unit acceptance using the same constrained offline Docker command above:
  **102 passed in 4.41s**, SQLiteStore coverage **93.51%** (threshold 80%).
- Final rerun after formatting the getter signature: **23 passed in 1.06s**;
  Ruff **All checks passed!**, format **2 files already formatted**, mypy
  **Success: no issues found in 1 source file**.
- Tester independently observed **102 passed in 4.31s** and the same coverage;
  that run stopped at the signature formatting check before mypy. The final
  coordinator rerun above supplies the subsequent successful checks.
- Not explicitly covered: first-ever partial scan containing IDs, repeated
  nonempty complete scans with an unchanged fingerprint, and a policy for empty
  channel/fingerprint strings. No scanner validation policy is claimed here.

Scan integration was deferred from this storage checkpoint and is completed below. The bounded legacy channel loader
cannot establish completeness and is not granted watermark advancement. A cursor
alone also does not prove that a remote playlist retains stable ordering: the
integration must not silently drop unseen IDs merely because an old ID reappears.

## Final scan integration and Sprint 0 closure (2026-12-10)

Sprint 0 is complete in the final scope explicitly accepted by the owner:
manifest evidence, durable sequential queue/fenced step leases, cue-aware fetch,
and honest channel watermarks. No additional Sprint 0 slices are planned. The
next work is Sprint 1 measurement on 500 videos, not full-corpus processing.
This is not a claim that Batch/extraction, deployment or autonomous ops are ready.

`ScanResult(video_ids, is_complete, window_size, error)` streams a fresh local
artifact under the collector lock (also inherited by its child). Complete is true
only for a successful, valid, unbounded scan. A successful empty channel is complete.
A timeout preserves valid rows already collected and exposes `error="timeout"`.
No successful manifest checkpoint is reused for polling.

CLI: `kf run --fetch-only --limit N [--scan-window N]`. Omitted window means an
unbounded channel inventory; `--limit` controls fetch steps, not inventory size.
The legacy per-channel video cap does not apply to this queue path. The configured
channel-count scheduling cap remains. Only `is_complete=True` calls
`checkpoint_channel_scan`, saving IDs plus completion atomically. Incomplete/window
results enqueue each valid ID without changing any watermark, even if fingerprint
changed. The old fingerprint is never consulted for skipping. Every ID is consumed,
including IDs appearing after old IDs. Empty complete scan advances completion
with `cursor=NULL`.

| Guarantee | Test target |
|---|---|
| Empty/full/window/error/malformed scan classification | `test_fresh_scan_result_contract` (six cases) |
| Fresh scan per call and mutual exclusion | `test_inventory_scan_is_fresh_and_serialized` |
| Timeout retains collected IDs | `test_inventory_timeout_is_incomplete` |
| Invalid window rejected | `test_inventory_rejects_invalid_window` |
| Old ID first does not hide later unseen IDs; partial IDs are queued | `test_queue_scans_all_ids_without_playlist_order_assumption` |
| Window with changed fingerprint leaves watermark untouched | `test_queue_window_and_fingerprint_change_never_claim_complete` |
| Four interleaved old/new IDs and empty inventories; checkpoint called only for complete | `test_queue_completion_gate_and_interleaved_ids` (four cases) |
| CLI forwards explicit window | `test_fetch_only_cli_accepts_explicit_scan_window` |

### Final evidence

All execution below used `kf-sprint0-tests:local`, `--memory=2g --cpus=1
--memory-swap=6g --network=none`. No paid API or real network scan was used.

- RED `c2743ec`: **13 failed, 34 deselected in 0.57s** for missing adapter/CLI and
  forbidden capped legacy scan. Explicit-gate RED `26fb400`: **4 failed,
  13 deselected in 0.51s** on the partially connected discovery branch.
- Adapter-only GREEN: **34 passed in 1.26s**.
- Full unit command: `COVERAGE_FILE=/tmp/kf-cov python -m pytest tests/unit -q
  -p no:cacheprovider --tb=short --cov=knowledge_factory.core.sqlite_store
  --cov=knowledge_factory.ingest.manifest --cov-report=term-missing --cov-fail-under=80`:
  **119 passed in 5.28s**, combined scoped coverage **95.24%** (378 statements,
  18 missed). Three new test lint warnings were then corrected.
- Final Ruff check for manifest and new tests: **All checks passed!**; format check
  for manifest/CLI/two test files: **4 files already formatted**; mypy SQLiteStore,
  manifest and CLI: **Success: no issues found in 3 source files**.
- Full-file CLI Ruff is still non-green: **14 existing diagnostics**, N806 and
  Cyrillic ambiguity warnings outside new scan blocks. No repository-wide lint
  success is claimed; prior lint debt was not rewritten as part of this sprint.
- Isolated snapshot containing only the new CLI blocks over committed HEAD:
  `python -m pytest tests/unit/test_queue_ingest.py tests/unit/test_manifest.py
  tests/unit/test_sqlite_store.py -q -p no:cacheprovider --tb=short`:
  **74 passed in 3.17s**. `python -m build --no-isolation --outdir /tmp/kf-dist`:
  **Successfully built knowledge_factory-0.1.0.tar.gz and
  knowledge_factory-0.1.0-py3-none-any.whl**. Source mounted read-only.
- Independent Python/correctness review approved the new scope without blockers.
  An advisory suggesting window validation occurred after manual enqueue was
  checked against the code and is inapplicable: validation precedes that loop.
- `sh -n scripts/pre-commit.sh .git/hooks/pre-commit` passed. The versioned script
  refreshes rtt without staging; local hook delegates via `exec scripts/pre-commit.sh`.
  Fresh clones must install the local hook explicitly; Git does not install it.

### Checkpoints and residual risks

Foundation GREEN `568b39f`; cue-aware fetch GREEN `5eeaac2`; watermark storage
GREEN `6699d1b`; index hygiene `b13d470`; scan RED `c2743ec` and `26fb400`.
The final GREEN commit containing this report closes scan integration and Sprint 0.
Regenerable `.rtt/context.txt` is no longer tracked; old commits remain unchanged.
Unrelated staged/runtime edits were excluded from the isolated snapshot/commit.

Remaining risks: full scans can take substantial time before fetching pending
work; a persistent channel-count cap always selects the leading configured
channels; incomplete enqueue is resumable/idempotent but not one atomic inventory;
SIGKILL can leave temporary scan artifacts; changed partial fingerprints leave the
old marker stored but never used for skipping; upstream metadata/order/availability
can change. `--scan-window` is documented for fetch-only and ignored by legacy run.
Whole-CLI dry-run side effects and existing lint debt remain unaddressed. Backup,
restore/systemd/OOM acceptance, external Batch transport and two-month autonomy
are not verified by these tests. No legacy annotations or flat transcripts were
imported or deleted. No push, PR, source publication or VPS changes occurred.
Sprint 1 must measure RSS, latency and cost on 500 videos before choosing limits
or committing to a full-corpus budget; paid/external work still needs its applicable
explicit authorization.
