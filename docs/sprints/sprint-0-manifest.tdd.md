# Sprint 0: channel manifest — TDD evidence

Status: manifest tests, real-child SIGKILL regression, lint, types and independent
review are green. Real enumeration visited all 210 sources: 208 succeeded, 2 returned
HTTP 404; the manifest is explicitly incomplete. Sprint 0 is not complete.

Next slice: [SQLite queue foundation evidence](sprint-0-sqlite.tdd.md).

## Approved scope and environment

Enumerate the staged `config/sources.yaml` snapshot chosen by the owner without
changing the working source file or the index version. The selected YAML was
validated inside Docker: 212 entries, 210 unique channel URLs, 2 exact duplicates.
Its SHA-256 is `e37061e0b887bbb1b2f378b0eff45c06d5775e6f93fa7cd9e14a74c1291193ff`.
The local private snapshot is `data/manifests/sprint0-A99hlN/sources.staged.yaml`
(directory mode 0700, file mode 0600; ignored by Git).

Collect `video_id`, original
source `channel`, nullable `title`, nullable `upload_date` (`YYYYMMDD`). No individual
metadata requests to fill dates. Explicit `/videos` URLs exclude Shorts/live tabs;
channel-root URLs enumerate upload tabs supported by yt-dlp.

One yt-dlp process at a time, disk-spooled output, resumable per-channel checkpoints,
no application settings, cookies, legacy import, host configuration or paid APIs.

Local image: `kf-sprint0-tests:local`, Python 3.13.17, yt-dlp 2026.8.19.
Only `src`, `tests`, and `pyproject.toml` are mounted for tests; no secrets/data.
All tests run with `--memory=2g --cpus=1 --memory-swap=6g --network=none`.
Actual resource values verified inside Docker:

```text
memory.max:      2147483648
memory.swap.max: 4294967296
cpu.max:        100000 100000
```

## RED / GREEN evidence

Commands below ran inside the constrained Docker container, not on the host.

| Stage | Command | Actual result |
|---|---|---|
| Baseline | `python -m pytest tests/unit -q -p no:cacheprovider` | 45 passed in 0.89s |
| RED | `python -m pytest tests/unit/test_manifest.py -q -p no:cacheprovider --tb=short` | 18 failed in 0.27s: missing manifest module |
| GREEN | Same focused command | 18 passed in 0.57s |
| Suite/coverage | `python -m pytest tests/unit -q -p no:cacheprovider --cov=knowledge_factory.ingest.manifest --cov-report=term-missing --cov-fail-under=80 -o cache_dir=/tmp/pytest-cache` | 63 passed in 2.07s; manifest 94.38%; one configuration warning |
| Lint | `ruff check --no-cache src/knowledge_factory/ingest/manifest.py tests/unit/test_manifest.py` | All checks passed |
| Format | `ruff format --check --no-cache src/knowledge_factory/ingest/manifest.py tests/unit/test_manifest.py` | 2 files already formatted |
| Types | `mypy --cache-dir=/tmp/mypy-cache --follow-imports=silent src/knowledge_factory/ingest/manifest.py` | Success: no issues found in 1 source file |

Active-branch checkpoints: `27e02f1` (RED tests only), `9164141` (GREEN).
Neither includes pre-existing staged application/config changes.

## Test specification

Targets below are in `tests/unit/test_manifest.py`.

| Guarantee | Test target | Result |
|---|---|---|
| Ordered unique channels; invalid source schemas rejected | `test_load_channels_deduplicates_and_preserves_order`, `test_invalid_sources_are_rejected` | PASS |
| Output contract and unavailable/impossible dates | `test_manifest_contract_and_null_dates`, `test_impossible_date_is_null` | PASS |
| Global dedup and serial source order | `test_global_dedup_and_serial_channel_order` | PASS |
| Flat unlimited command, disk output, minimal child environment | `test_command_is_flat_unlimited_and_does_not_inherit_secrets` | PASS |
| Partial/malformed input is never complete | `test_partial_channel_does_not_hide_other_channels`, `test_malformed_records_make_run_incomplete` | PASS |
| Timeout recorded; subsequent channels continue | `test_timeout_is_recorded_and_processing_continues` | PASS |
| Resume skips success, retries partial | `test_resume_skips_success_and_retries_partial` | PASS |
| Source fingerprint mismatch rejected | `test_changed_source_list_cannot_reuse_checkpoint` | PASS |
| Corrupted artifact refetched | `test_corrupted_channel_artifact_is_refetched` | PASS |
| Incomplete CLI exits nonzero | `test_cli_returns_nonzero_for_incomplete_manifest` | PASS |

## Real-child SIGKILL regression (2026-12-10)

Journey: restarting a killed collector must not start another yt-dlp while its
previous child is still alive. The test substitutes only the network command,
launching an actual isolated Python child synchronized with a socketpair.

- RED: constrained Docker, `python -m pytest tests/unit/test_manifest.py -q
  -p no:cacheprovider --tb=short -k live_child`: **1 failed, 23 deselected in
  0.30s**, `DID NOT RAISE RuntimeError`. Checkpoint: `05b46ab`.
- Minimal fix: pass the existing flock descriptor to the child with `pass_fds`.
  The inherited open-file description retains the lock after collector SIGKILL;
  restart is rejected until the child exits. No PID-based killing is used.
- GREEN: constrained Docker, `python -m pytest tests/unit -q -p no:cacheprovider
  --cov=knowledge_factory.ingest.manifest --cov-report=term-missing
  --cov-fail-under=80`: **69 passed in 2.99s**, coverage **96.63%**.
- `ruff format --no-cache` reformatted the two scoped files;
  `ruff check --no-cache`: **All checks passed!**
- `mypy --cache-dir=/tmp/mypy-cache --follow-imports=silent
  src/knowledge_factory/ingest/manifest.py`: **Success: no issues found in 1 source file**.
- Focused GREEN rerun of the same RED target: **1 passed, 23 deselected in 0.17s**.
  Format check: **2 files already formatted**; `git diff --check`: exit 0.
- Additional tests cover checkpoint preservation under SIGKILL, real interprocess
  flock rejection, empty-channel resume, spawn failure continuation and complete CLI.
- All runs used `--memory=2g --cpus=1 --memory-swap=6g --network=none`.
- This prevents concurrent children within the same output directory; it does not
  kill an orphan automatically or claim exactly-once network requests. After parent
  death the operator must wait for child exit before retrying. Separate output
  directories are separate runs and do not share the lock.

## Real enumeration result (2026-12-10)

Executed sequentially in `kf-sprint0-tests:local`, with `--init`, current-user UID/GID,
`--memory=2g --cpus=1 --memory-swap=6g`, explicit `PYTHONPATH=/app/src`, source code
mounted read-only and only the approved private run directory mounted writable.
Network was enabled for this actual YouTube enumeration, unlike unit tests.

Command inside container:

```text
python -m knowledge_factory.ingest.manifest
  --sources /run/manifest/sources.staged.yaml
  --output /run/manifest/results --timeout 1800
```

Final report timestamp: `2026-12-10T10:30:38.039742+00:00`.
Exit code **1**, as required for `complete=false` (two source errors).

| Metric | Observed value |
|---|---:|
| Source entries / unique URLs | 212 / 210 |
| Successful sources | 208 |
| Failed sources | 2 (HTTP 404 after retries) |
| Valid emitted rows | 44,048 |
| Unique videos | 39,862 |
| Duplicate video rows | 4,186 |
| Missing upload dates | 39,862 (100%) |
| Manifest size | 7,886,250 bytes |
| Paid API cost | $0 |

Private results: `data/manifests/sprint0-A99hlN/results/`.
Manifest SHA-256: `6882ad7c17d875b2eb966ed666c61e2a7bb639a5e4dc61b378ad027b86894b39`.
Report/checkpoint agree; all 210 artifact hashes and the final manifest hash match;
unique-ID and missing-date counts were independently recomputed in an offline
Docker container with the same 2g/1-CPU/6g limits:

```text
PASS: report/checkpoint agree; 210 artifact hashes and final manifest hash match
PASS: 39862 unique video IDs; 39862 missing dates; 44048 emitted rows
```

Source URLs, titles and manifest contents remain local and are not included in this report.

This is a measured available corpus, not a complete inventory. No failed source
was silently removed and no individual metadata requests were made to fill dates.
The previous ~14k estimate is superseded by at least 39,862 observed unique videos;
full-corpus cost and runtime assumptions must be remeasured in Sprint 1.
The pinned yt-dlp emitted an older-than-90-days warning; dependencies were not
silently upgraded during collection.

## Known gaps, errors and spend

- Standalone CLI smoke test initially failed with `ModuleNotFoundError` because
  the image mounts `src` without installing the package (pytest supplies its own
  pythonpath). Repeating `python -m knowledge_factory.ingest.manifest --help`
  with `-e PYTHONPATH=/app/src` passed. Real enumeration must use that explicit
  source path; the yt-dlp child remains isolated with `-I` and a minimal environment.
- Independent Python review: **APPROVE**, no concrete critical/high blockers.
  The reviewer confirmed inherited flock semantics and timeout child reaping.
  Independent probes were not constrained-Docker acceptance and are supplemental.
- After collector SIGKILL its timeout no longer runs: an orphan can retain the
  lock beyond the configured timeout. Bounded orphan lifetime requires supervision.
- Manifest/report are individually atomic, not a two-file transaction: consumers
  must verify the report's `manifest_sha256` before trusting the pair.
- `complete=true` means successful enumeration of what upstream exposed, not proof
  that private/deleted/unavailable historical videos were all returned.
- Two HTTP 404 source errors keep `complete=false`; no source configuration was changed.
- systemd/OOM/crash-loop/backup acceptance belongs to later Sprint 0 steps.
- Flat playlists omit dates in this run; unavailable videos may also be omitted.
- An initial Ruff invocation reported a cache permission error. Later focused checks
  used `--no-cache` and passed. A raw-regex lint correction was made in one test.
- The coverage command unnecessarily included `cache_dir` with its provider disabled,
  producing a warning. Omit that override in subsequent runs.
- Paid LLM/TTS/Whisper API spend: **$0**.
