# KF R22 — pilot preflight checkpoint (BLOCKED; no provider calls)

Base: review/kf-r14-offline-verified-20270101, commit
1df79a917898d351426328737de19ea7308cad4d (parent
d52ebc666457fad0e021df144485b740de098b0c). This is an isolated review branch.
No changes to production code, existing tasks, VPS, source accounts or live data.

## Evidence and boundaries

- Prior live pilot: 3 source videos, 1,626 fetched cues, two complete and one
  partial parse error, 10 mechanisms, 11 verified citations, 53 rejected
  candidates, $0.02304608 recorded. The videos did not form a common cluster.
- R14 on a constrained, network-disabled VPS container: three Delta tests
  passed; prior candidate hashes matched; Ruff and formatting passed. The
  R14 fixtures were synthetic and do not establish live model quality.
- R22 uses two *actual passages from this owner's repository* (AGENTS.md and
  docs/handoff/05-ACCEPTANCE.md). The passages were checked for exact verbatim
  inclusion in the local R14 copy. Their hypothetical video IDs and cue times,
  explicit common cluster membership and scripted provider replies are
  **synthetic**. They are never published or attributed to a real video.
- New staged tests: successful bounded repair after invalid JSON; two invalid
  replies quarantined; permanent 404 model rejection; ambiguous timeout
  holding its reservation; exhausted budget stops before transport.
  Reopening a disposable SQLite DB must not resend or spend again. Previously
  verified R14 tests also cover the length rejection and committed receipt
  after a simulated crash.
- Added a standalone short worker dry preflight (20 seconds, at least two
  cycles, zero prices/budgets, zero queued sources, no API credentials or
  delivery, independent SQLite integrity checks). It has no production mount.
  This is deliberately not an actual 24-hour observation.
- Local read-only Cloud Computer: only listed environment, no docker binary.
  AGENTS.md requires Docker for application tests. New files compiled to AST
  in memory; no Python application tests, Ruff, full build or service probe
  executed. Nothing spent, no API calls, no deployment.
- File checksums (static content):
  - tests/unit/test_delta_r22_pilot.py: SHA-256
    36c9968fee550c352dc5e69325af58f82c213924a5893aadfb373a9087bfe664
  - scripts/r22-pilot-preflight.py: SHA-256
    1f74f10bf235706ac79bb5b76068603313413cfb352da78b199809cc9a74262f

## Next gate: isolated Docker, not production

On an already authorized Docker host, use a fresh checkout of this review
branch at its confirmed commit. Do not mount the existing instance,
configuration, cookies, credentials, data directory or queue database.
Use a trusted pinned build from the repository snapshot and uv.lock; the image
contains tests but does not include docs or scripts. Commands below are
**pending**, not a record of execution.

```bash
set -euo pipefail
REV=$(git rev-parse HEAD)
test -z "$(git status --porcelain)"
python3 scripts/check_snapshot.py
export KF_TEST_IMAGE="kf-r22-offline:${REV}"
docker build --label "org.opencontainers.image.revision=${REV}" \
  -f docker/test/Dockerfile -t "$KF_TEST_IMAGE" .
docker image inspect "$KF_TEST_IMAGE" --format '{{.Id}}'
# Existing isolation, full tests, Ruff, mypy, wheel smoke:
bash scripts/check_offline.sh
docker run --rm --pull=never --memory=2g --cpus=1 --memory-swap=6g \
  --network=none "$KF_TEST_IMAGE" python -m pytest -q \
  tests/unit/test_delta.py tests/unit/test_delta_r14.py \
  tests/unit/test_delta_r22_pilot.py
# Probe uses an isolated writable tmpfs only, no host mounts:
docker run --rm --pull=never --memory=2g --cpus=1 --memory-swap=6g \
  --network=none --read-only --user 65534:65534 --cap-drop=ALL \
  --security-opt=no-new-privileges \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777 \
  -i "$KF_TEST_IMAGE" python -I - < scripts/r22-pilot-preflight.py
```

Record image SHA, cgroup values (including actual swap), elapsed times and
exit codes. Any failure blocks the gate; do not lower invariants to get green.
The existing repository CI workflow is workflow_dispatch only, and the cloud
computer lacks Docker; no CI run was triggered. A clean hosted CI may also
lack the required physical swap: retain that failure as BLOCKED rather
than claiming full release readiness.

## Before live 24-hour pilot

1. Reproduce the locked runtime release including Deno/EJS and test the same
   candidate image. R14 fixed private Deno HOME/DENO_DIR; the test Dockerfile
   does not itself install a production Deno runtime. Confirm exact binary
   versions, provenance and hash separately.
2. Select two to three actually authorized related sources (or imported cue
   files) and prove *real* common-cluster selection and live Delta with a
   separately approved measured tariff and conservative cap. Human review
   must compare original quotations, intervals, rejected candidates and
   actual evidence. Never re-send unknown requests or loosen the fact gate.
3. Separately approve budget/provider model and intended source access; use
   no live delivery unless the owner explicitly approves the destination
   and profile. If using imported authorized cues, a personal YouTube login
   is not necessary for this gate.
4. Save the verified code/image SHA, isolated database and a read-only
   observation log. Run a single worker without deployment changes, then
   hold the same process, image and limits for 24 continuous hours.
   At 5-minute intervals record elapsed time, memory/swap/CPU/disk,
   OOM/restarts, queue progress, errors, ledger totals and unknown charges.
   Stop on budget overrun, unverified evidence, unknown external operation,
   repeated integrity/resource failure or loss of the immutable image/process.
   Never combine shorter runs into a continuous 24-hour result.
5. Confirm final integrity/foreign keys, restart/receipt reconciliation,
   independent operator relevance review and rollback before marking pilot
   ready. No new credentials, account creation, paid API authorization or
   production actions requested from the owner by this checkpoint.
