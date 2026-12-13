# Sprint 1: 500-video measurement — TDD evidence

Date: 2026-12-13. **Status: measurements complete; isolated GREEN acceptance passed.**
The agreed 500-ID first pass and four synthetic sizes are complete. The embedding
pilot used the only 20 ready videos rather than refetching to reach 50. Missing
HTTP failure details and real-data sample size remain explicit evidence limits,
not reasons to start additional Sprint 1 slices.
Related evidence: [Sprint 0 manifest](sprint-0-manifest.tdd.md) and
[SQLite/fetch closure](sprint-0-sqlite.tdd.md).

## Scope and decisions

Measure a fixed 500-video sample before making Sprint 2–3 capacity and budget
choices. No full 50k run, extraction/delta, production deployment, publication,
or new changes to `filter.py` / `publish.py` are part of this task. Those files
already had unrelated working-tree changes; they were not rewritten here.

The owner authorized **at most $1 total** for OpenRouter embeddings, and Docker
runtime-only loading of `config.local/.env`. This does not authorize inspecting,
printing, committing, or publishing that file or other secrets. Paid embedding
requests completed at **$0.00101250 total**. The owner requested a 50-video pilot before
any larger embedding run; only 20 ready transcripts exist in this sample, so
that pilot is capped at those 20 rather than starting a new fetch. The $1 budget
is **embeddings only**. Whisper is disabled, no-subs videos are skipped, and any
Whisper work belongs to Sprint 2 with a separate budget. A GREEN commit is now
authorized after the final measurement report and checks; no push or PR is authorized.

## Measurement contract

- `measurement.py` is an isolated CLI, not the production pipeline. Sample
  selection uses deterministic bottom-k SHA-256, deduplicated by video ID,
  independent of manifest row order. The sample is verified against the
  manifest/report hash before the final CLI permits network fetching.
- Fetch is sequential, with `--sleep-subtitles 3`, explicit selected Russian/
  English subtitle patterns, timed VTT/SRT only, and no Whisper or legacy flat
  transcript reuse. The production-shaped SQLite queue stores raw subtitles,
  revision hash and cues through the existing atomic fetch checkpoint.
- `ready`, `no_subs`, and `error` remain separate. `no_subs` means a successful
  download produced no usable timed cues in the selected languages; it does
  not prove that no subtitles exist in any language. Exceptions are errors.
- A lock rejects a second measurement worker. Durable `started` intent blocks
  automatic resume after an interrupted external call, rather than refetching
  to reconstruct missing metrics. Output directories are private; no source
  URLs, titles, channels, IDs, transcript text, or secrets are reported here.
- The final isolated downloader uses `python -I -m yt_dlp`, ignores user config
  and cache, and passes only PATH/HOME/LANG. It does not inherit credentials,
  proxy settings, cookies, or the application's legacy cookie fallback.
- SQLite live DB/WAL/SHM and closed/checkpointed sizes are separate measurements.
  Cue-table and primary-key-index allocated pages are measured with `dbstat`.
- Each resource stage uses a fresh cgroup. Kernel `memory.peak`, current RAM/swap,
  limit/CPU settings, OOM events, Python RSS and child RSS are kept distinct.
  RSS and cgroup accounting need not agree, including for shared/file-backed pages.

## TDD and independent review

Tests: `tests/unit/test_measurement.py` and
`tests/unit/test_measurement_embeddings.py`.

| Contract | Evidence |
|---|---|
| Stable unique sample, hash-bound manifest, invalid input rejection | Sample/provenance tests |
| Error versus no-subs, checkpointed resume, actual SQLite storage | Fetch/storage tests |
| Subtitle pause, invalid pause rejection | Cue-aware downloader test |
| No inherited credentials/config/cookies in isolated downloader | Downloader regression |
| Interrupted intent and invalid-cue commit must not cause silent refetch | Recovery tests |
| Single measurement worker | Lock test |
| Decimal cost; unknown is not zero | Cost test |
| Cgroup availability and 20% memory headroom | Resource tests |
| Single-threaded HDBSCAN fit, finite matrix and real-vector provenance | Clustering test |
| Reserve budget before POST; unknown blocks repeat; SDK retry disabled | Embedding tests |
| Exact verified sample inventory, receipt reuse, vector provenance | Embedding regression/CLI tests |
| Alternate output cannot reset source budget or unknown receipts; shared lock | Source-authorization regressions |

Recorded RED → GREEN checkpoints:

1. Initial RED: **7 failed in 0.29s**, missing measurement module and subtitle
   pause argument. Initial GREEN: **7 passed in 14.04s**.
2. Downloader/provenance regression RED: **2 failed, 1 passed, 7 deselected in
   0.29s**, missing `verify_sample` / `isolated_download`; implemented and covered.
3. Embedding provenance RED: **1 failed, 4 deselected in 0.24s**, missing
   `sample_ids`; fixed with exact queue/sample equality, terminal queue statuses
   and an immutable source fingerprint in the embedding contract.
4. Cross-output budget regression RED: **3 failed, 6 deselected in 0.72s**;
   after binding source authorization to one output and sharing a source lock,
   GREEN: **3 passed, 6 deselected in 0.47s**. These are offline mocked transports,
   covering completed and unknown receipts plus competing output locks.

Independent review found inherited downloader credentials/config, unverified
sample/queue provenance, and a cross-output budget-reset path. Each received
focused regression coverage and a correction. The final source-authorization
re-review confirmed the blocker resolved, with no further concrete blocker in
those ranges. This is static review, not evidence of another real provider call.

## Constrained acceptance

Image: `kf-sprint1-measurement:local`, Python **3.13.17**, built with only
`docker/measurement` as the build context (not project data or secrets).
`docker/measurement/Dockerfile` extends `kf-sprint0-tests:local` with
NumPy **2.3.5**, SciPy **1.16.3**, scikit-learn **1.7.2**, and tiktoken **0.12.0**.
BLAS/OMP thread counts are one. Every test and resource run uses:

```text
--memory=2g --cpus=1 --memory-swap=6g
```

Observed cgroup v2 limits are 2,147,483,648 bytes RAM, 4,294,967,296 bytes swap
allowance, and `cpu.max=100000 100000`. The swap allowance is not a claim that
Docker creates host swap. Fetch did show nonzero swap usage during an interim
observation; synthetic clustering had zero current swap at its final snapshots.
Neither snapshot is a lifetime swap-peak measurement.

Final acceptance uses an isolated snapshot of Sprint 0 `b6c1fc4` plus exactly
these eight intended paths: the four new Python files, the measurement Dockerfile,
this report, and only the measurement extensions in `core/llm.py` and
`ingest/youtube.py`. It excludes all other staged/unstaged runtime and configuration
changes. The snapshot is mounted read-only with `--network=none`; no private data
or secret environment is provided. Commands inside that container, in order:

```sh
ruff check --no-cache src/knowledge_factory/measurement.py \
  src/knowledge_factory/measurement_embeddings.py \
  tests/unit/test_measurement.py tests/unit/test_measurement_embeddings.py
ruff format --check --no-cache src/knowledge_factory/measurement.py \
  src/knowledge_factory/measurement_embeddings.py \
  tests/unit/test_measurement.py tests/unit/test_measurement_embeddings.py
mypy --cache-dir=/tmp/mypy-cache --follow-imports=silent \
  src/knowledge_factory/measurement.py \
  src/knowledge_factory/measurement_embeddings.py
COVERAGE_FILE=/tmp/coverage python -m pytest tests/unit -q -p no:cacheprovider \
  --cov=knowledge_factory.measurement \
  --cov=knowledge_factory.measurement_embeddings \
  --cov-report=term-missing --cov-fail-under=80
python -m build --no-isolation --outdir /tmp/dist
```

The earlier broad working-tree run passed **139 tests in 34.97s** and checked six
formatted files / three typed modules, but it included unrelated work and is not
the acceptance result for the isolated commit. The first isolated run exposed two
config dependencies: **2 failed, 117 passed in 36.13s**. Those were fixed without
committing `config.py`: the measurement downloader owns its fixed 2-second
request pause, and settings/tests use Sprint 0's existing `fallback="skip"` contract.
The cue-fetch path has no Whisper call. The corrected snapshot passed all 119 tests.

Final isolated output:

```text
All checks passed!
4 files already formatted
122 passed in 35.05s
measurement.py: 95%; measurement_embeddings.py: 94%
Required test coverage of 80% reached. Total coverage: 94.64%
Success: no issues found in 2 source files
Successfully built knowledge_factory-0.1.0.tar.gz and knowledge_factory-0.1.0-py3-none-any.whl
```

Full-file lint of the two extended legacy files is **not clean**. The isolated
snapshot retains HEAD's **43 diagnostics** (4 in `core/llm.py`, 39 in
`ingest/youtube.py`), with **zero added `(code, message)` diagnostic multiplicities**
per file. New `Callable` uses `collections.abc`, without sweeping existing imports.
The earlier working-tree count of 33 reflected unrelated edits; it is not claimed
for this commit. Existing lint debt was not suppressed or broadly rewritten.
The clean Ruff and format results above cover the two new modules and two tests;
there is no claim that the repository's full legacy lint/format baseline is green.
An expanded mypy run including `core/llm.py` also reports **three pre-existing
`chat()` errors**: the chat `messages` argument type and two `APIError` calls
without `request`. Checking HEAD's unchanged `llm.py` reproduces the same three
messages (lines 70/77/86 there, 81/88/97 after the new method). The new `embed()`
method adds no type diagnostic. These existing errors are not hidden by the clean
two-module result or swept into this sprint.

The earlier **six format-checked Python files were intentional**: the four new
files are `measurement.py`, `measurement_embeddings.py`, `test_measurement.py`
and `test_measurement_embeddings.py`; the other two are `core/llm.py` and
`ingest/youtube.py`, which receive the embedding method and optional downloader
arguments. Checking them did not add files to Git. The isolated commit does not
include their unrelated working-tree formatting/runtime edits; only the explicit
measurement blocks are included. Existing staged/unstaged edits remain separate.

## Real 500-video fetch — complete, pre-hardening

Private, ignored evidence root: `data/measurements/sprint1-2OSw0Z9s/`.
The manifest/report remain under `data/manifests/sprint0-A99hlN/results/`.
The sampled inventory was independently reverified with the final code:

```text
verified_sample_size: 500
sample_sha256: f9f165d114ddc2e3f04bd9d522441e3e9e277fa6a5ab34627675f70c3e9a1df5
```

Final queue integrity check: **ok**. All 500 IDs were attempted exactly once at
the measurement level; the pre-hardening yt-dlp runner may perform internal
retries. SQLite queue statuses are 43 `fetched` and 457 `failed`; the 43 fetched
rows split into 20 `ready` and 23 `no_subs`:

| Result | Videos | Share |
|---|---:|---:|
| Usable timed cues (`ready`) | 20 | 4.0% |
| Successful fetch without usable selected-language cues (`no_subs`) | 23 | 4.6% |
| Fetch exception (`failed`) | 457 | 91.4% |
| Unattempted / interrupted | 0 | 0% |

All failures have saved `last_error=RuntimeError` from the downloader's nonzero
exit. HTTP status/stderr was not retained by the cue-fetch API, so **the underlying
causes cannot be recovered from this run**. A timeout, authentication error,
rate limit, or unavailable video must not be claimed as the established cause.
The successful no-subs category does not distinguish absent language tracks from
unusable/missing timed cues. No Whisper fallback was run; the cue-fetch function
has no Whisper path, and the active child was checked as subtitle-only.

### Time and storage

| Metric | Measured / qualified extrapolation |
|---|---:|
| Whole invocation wall time | 10,742.568 s (2 h 59 min) |
| Sum of timed fetch attempts | 10,727.563 s |
| Mean per attempted video | 21.455 s |
| p50 / p95 fetch attempt | 16.626 s / 38.754 s |
| 50k first-pass attempts at observed mean | 1,072,756 s / 12.416 days |
| Stored cues from 20 ready videos | 4,370 |
| Cue table + primary-key index allocation | 1,187,840 bytes |
| Mean allocated cue bytes per ready video | 59,392 bytes |
| Mean cue bytes per sampled attempt, including failures/no-subs | 2,375.68 bytes |
| 50k cues at observed 4% ready yield | 118,784,000 bytes |
| 50k ready-video cues, conditional on successful access | 2,969,600,000 bytes |
| Closed full SQLite database | 2,121,728 bytes |
| Closed full DB projected over 50k attempts at observed yield | 212,172,800 bytes |
| Live DB / WAL / SHM | 2,080,768 / 4,511,432 / 32,768 bytes |
| Live total | 6,624,968 bytes |

These are first-pass projections with severe availability bias, **not time or
storage for 50k successfully fetched videos**. The low observed-yield DB estimate
must not be used as the cost of a complete corpus. The cue-only arithmetic fits
about 505,118 ready videos in decimal 30 GB, but excludes raw subtitles, vectors,
queue overhead, WAL, logs, backups, OS and free-space reserve; it is not a VPS
capacity promise. Allocated pages include table/index overhead, not just text.

Fetch Python peak RSS: **41,992,192 bytes**; child peak RSS: **80,748,544 bytes**;
whole-cgroup memory peak: **113,635,328 bytes**. No OOM events. Final current swap
was **14,295,040 bytes**; no lifetime swap peak was measured. The mechanical
cgroup-based 20% candidate is **MemoryMax=136,362,394 bytes**, with
**MemoryHigh=122,726,154 bytes**. This is a fetch-only candidate, not the final
limit for all worker steps or evidence about the Telegram bot.

### Downloader version boundary

**fetch validated pre-hardening; hardened pending**.

This live process began before the final downloader and CLI provenance hardening.
Its container was mounted without `config.local`, secret environment injection,
or cookie/cache data, but it did not execute the final isolated downloader.
Reverifying the sample does not retroactively replace the code used for calls.
The owner explicitly accepted this as nonblocking for Sprint 1: after closure,
a **separate validation on 10–20 videos with the final configuration** is required.
That validation is not started here and must not be confused with another 500 run.

Final-code fetch invocation for that later bounded validation:

```sh
python -m knowledge_factory.measurement fetch --live \
  --manifest /input/manifest.jsonl --report /input/report.json \
  --sample /input/sample.json --output /output/fetch --sleep-subtitles 3
```

The present CLI deliberately verifies the fixed 500-ID sample. A later 10–20-video
validation needs an explicit bounded selection while retaining that provenance;
the command above is not yet an implementation of that smaller validation.

## Embeddings — completed pilot on the 20 available videos

Public catalog observed on 2026-12-13:
`https://openrouter.ai/api/v1/embeddings/models`.
Model: **`openai/text-embedding-3-small`**; prompt price **$0.00000002/token**, or
**$0.02/million input tokens**. Public snapshot: `pricing/models.json`.
The measurement uses sequential single requests through existing `LlmClient`,
**not Batch**; no advertised Batch discount is assumed. No Batch/extraction
transport is implemented by this measurement work.

The requested initial pilot was 50 videos, **not an automatic 500-video run**.
Only 20 videos in the finished sample have usable cues. The pilot therefore used
all 20, with no replacement fetch, no 50-video claim, and no further paid stage.
Offline preflight found 243,401 UTF-8 cue-text bytes, 52 chunks and a conservative
reserve of $0.005966424, below the cumulative authorized $1 ceiling.

| Pilot metric | Result |
|---|---:|
| Distinct actual videos | 20 |
| Completed embedding requests / unknown | 52 / 0 |
| Provider-reported input tokens | 50,625 |
| Provider-reported cost | **$0.00101250** |
| Tariff cross-check | $0.00101250 |
| Elapsed time, including sequential throttling | 102.633 s |
| Mean cost per ready video | $0.000050625 |
| 500 ready videos at that mean | **$0.02531250** |
| 50k ready videos at that mean | **$2.53125000** |
| 50k attempts at observed 4% ready yield | $0.10125000 |

Receipt ledger `embeddings-pilot/receipts.sqlite3`: integrity **ok**, 52 `done`
records, 50,625 tokens, no unknown submissions. Total paid exposure for this
Sprint 1 measurement is $0.00101250; no second embedding run was started.
The amounts are provider-reported request costs, not an independent account
balance reconciliation, tax/credit-purchase fee estimate, or future price promise.

**Budget decision:** the $30–60 hypothesis is not supported for this embedding
model and pooling/chunking scheme: the conditional 50k-ready projection is
$2.53. This says nothing about Whisper, extraction/delta, TTS or future models.
Twenty accessible transcripts are a small, availability-biased pilot, not a
confidence interval for the whole corpus. Retain explicit spending ceilings and
refresh pricing for future work; do not authorize the full corpus from this result.

UTF-8 chunks are bounded at 6,000 bytes without truncation; video vectors are a
byte-weighted chunk mean, L2-normalized. SDK hidden retries are disabled. Durable
conservative reserves precede POST; an uncertain response stays `unknown` and
prevents automatic resubmission. Budget exposure, reported tokens/cost and tariff
estimates are separate. The verified 500-ID sample must exactly match terminal
`fetched|failed` queue inventory; an immutable full-inventory fingerprint rejects
changed/foreign sources on resume. Final offline hardening also canonicalizes the
source path, takes a shared queue-parent `.embedding-authorization.lock`, and
atomically/fsyncs `.embedding-authorization.json` to bind that source directory to
one canonical output. A different output is refused before POST, including after
an unknown receipt; the output lock remains as well. The private source directory
must be writable for these authority files and they must be retained with the
ledger. Deliberately deleting/moving authority or copying sources to a fresh
location does not create another spending authorization. This guard was added
after the completed paid pilot and validated offline only, without another API run.

Only this authorized embedding container received runtime
`--env-file config.local/.env`. Neither the application nor this session opened
or displayed the file contents. Other measurement stages received no secret env.
The embedding stage's cgroup peak was **81,629,184 bytes**, Python peak RSS
**81,616,896 bytes**, OOM events zero, final current swap zero.

CLI used with the mounted private artifacts:

```sh
python -m knowledge_factory.measurement_embeddings --live \
  --queue /run/measurement/fetch/queue.sqlite3 \
  --sample /run/measurement/sample.json \
  --manifest /input/manifest/manifest.jsonl --report /input/manifest/report.json \
  --pricing-snapshot /run/measurement/pricing/models.json \
  --output /run/measurement/embeddings-pilot
```

Vectors have genuine per-video provenance and 1,536 dimensions. A separate,
network-disabled HDBSCAN fit on these **20 real vectors** took **0.003593854 s**,
Python peak RSS **134,676,480 bytes**, cgroup peak **116,609,024 bytes**;
all 20 were noise, zero clusters. This is not a real 500/5k clustering acceptance
or evidence of useful corpus clusters; no chunks or synthetic rows are counted
as additional videos.

## HDBSCAN — synthetic resource evidence

Implementation: `sklearn.cluster.HDBSCAN(min_cluster_size=5, metric="euclidean",
n_jobs=1)`, no UMAP or explicitly constructed dense precomputed-distance matrix.
Each fit ran in its own fresh constrained, network-disabled container. Fixtures
are normalized float32, 1,536 dimensions, ten Gaussian groups, deterministic seed
20261213. Matrix generation was a separate preceding container, not part of fit
wall time or the fit container's memory peak. The 500/5k pair and 10k/20k pair
were generated in separate runs with the same recipe/seed. Files and summaries:
`synthetic/`. All sizes ran sequentially, not concurrently with paid embeddings.

| Synthetic rows | Fit seconds | cgroup peak bytes | Python peak RSS bytes | Final swap.current | OOM kills |
|---:|---:|---:|---:|---:|---:|
| 500 | 0.378206549 | 100,102,144 | 148,017,152 | 0 | 0 |
| 5,000 | 31.324803919 | 183,635,968 | 235,069,440 | 0 | 0 |
| 10,000 | 126.991849939 | 362,389,504 | 328,077,312 | 0 | 0 |
| 20,000 | 482.542209774 | 477,896,704 | 524,423,168 | 0 | 0 |

All four completed under the requested limits and found ten synthetic clusters.
For 20k, Python RSS is **500.1 MiB** and cgroup peak is **455.8 MiB**, both below
1.5 GB; even the larger RSS figure plus 20% remains below that budget. These
values measure different accounting domains: `memory.peak` is whole-cgroup
charged memory, not a sum of process RSS. No lifetime swap peak was measured.

**Decision:** drop the unmeasured blanket rule "N > 10k requires subsampling".
Do not implement a subsample/assignment pipeline for Sprint 3 now. A full-data
HDBSCAN trial is the default through the measured 20k synthetic size; for 50k,
keep a resource gate rather than introducing speculative fallback code. Fitting
20k does **not prove 50k will fit**, nor does this synthetic geometry establish
corpus quality or a real-data threshold. No 50k run was started. A future failure
of the actual full-data resource gate, not a hardcoded 10k cutoff, would justify
reconsidering subsampling. A genuine 500/5k corpus fit is unavailable because only
20 distinct real transcripts were fetched; chunks are not additional videos.

The mechanical cgroup-only `ceil(peak * 1.20)` candidates are 120,122,573;
220,363,162; 434,867,405; and 573,476,045 bytes for 500/5k/10k/20k respectively.
The final memory recommendation also considers the larger observed process RSS;
these isolated synthetic stage candidates are not silently applied to production.

## MemoryMax recommendation and closure boundary

For systemd's whole-cgroup ceiling use at least cgroup peak plus 20%. To avoid
recommending a limit below observed process RSS in these runs, the conservative
candidate below is `ceil(max(cgroup_peak, Python_peak_RSS, child_peak_RSS) * 1.20)`.
Child `ru_maxrss` is the maximum child RSS, not the sum of simultaneously running
children; whole-cgroup peak captures the sequential fetch process tree.

| Stage | cgroup peak bytes | Largest reported process RSS bytes | Conservative MemoryMax bytes |
|---|---:|---:|---:|
| Fetch 500 attempts | 113,635,328 | 80,748,544 | 136,362,394 |
| Embeddings, 20 ready videos | 81,629,184 | 81,616,896 | 97,955,021 |
| Real HDBSCAN, 20 vectors | 116,609,024 | 134,676,480 | 161,611,776 |
| Synthetic HDBSCAN, 500 | 100,102,144 | 148,017,152 | 177,620,583 |
| Synthetic HDBSCAN, 5k | 183,635,968 | 235,069,440 | 282,083,328 |
| Synthetic HDBSCAN, 10k | 362,389,504 | 328,077,312 | 434,867,405 |
| Synthetic HDBSCAN, 20k | 477,896,704 | 524,423,168 | **629,307,802** |

The largest observed stage supports a **provisional worker MemoryMax=601M**
(systemd binary MiB = 630,194,176 bytes), rounded upward; **MemoryHigh=540M**
(566,231,040 bytes), rounded downward from 90%. This is below 1.5 GB, leaves room
within a 2 GB machine, and is based on the measured worker steps through synthetic
20k, **not verified for 50k, extraction, long-running accumulation or the bot**.
No unit file or VPS configuration is changed in this measurement-only sprint.
A production rollout must enforce its actual workload gate, not treat this
provisional recommendation as a deployment/OOM-isolation acceptance result.

Sprint 1 closes at the owner's requested measurement boundary, with no additional
slices: 500 first-pass fetch attempts, an availability-limited 20-video embedding
pilot, four synthetic HDBSCAN sizes, actual 20-vector smoke fit, resource/cost
figures and an isolated GREEN code commit. Explicit limitations carried forward:

- **fetch validated pre-hardening; hardened pending**: separately validate final
  configuration on 10–20 videos after this sprint, without another 500 run.
- Underlying HTTP reasons for 457 `RuntimeError` failures were not retained;
  no invented root-cause breakdown or successful-50k throughput is claimed.
- A 50-video pilot and real 500/5k clustering were impossible with only 20 ready
  transcripts. No replacement fetch or blind remaining embeddings were started.
- No 50k resource proof, useful real-data clusters, independent account-balance
  reconciliation, production systemd limit validation, or bot memory measurement.
- Whisper remains off; Sprint 2 requires its own scope and budget. No automatic
  spend of the unused portion of $1 is authorized by closing this measurement.
