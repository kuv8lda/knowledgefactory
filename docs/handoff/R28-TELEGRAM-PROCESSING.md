# KF R28: durable local text processing and receipt fences (runtime pending)

Base R27: `093bdedefa581554b8a03f011e9cfa92f02a4324`, 372 isolated Docker
tests passed ([run 53168926448](https://github.com/kuv8lda/knowledgefactory/actions/runs/53168926448)).
Test-first snapshot `2e276395163bc711fbfaf764787a7a4eb9192da3`.

## Same sidecar, no fake video ID

Only the existing R26 private Telegram intake sidecar is changed. Its immutable
source/message/revision tables are preserved. Schema v2 adds a persistent
source enable fence and a processing table with foreign keys to exact message
revisions. A v1 sidecar upgrades transactionally; a foreign or incomplete DB
is rejected without migration. No existing YouTube queue/evidence/budget
schema, source accounts, worker service or VPS configuration is changed.

`TelegramTextProcessor.claim` selects one eligible source revision for an
explicitly approved channel. A job identity binds stable provider source,
revision, approved reference and local preview version. There is one active
lease per channel, lasting at most 1,800 seconds. Expiration allows re-claim
with a monotonically increasing token; previous owners/tokens cannot finalize.
The actual source and hash are checked from SQLite, not trusted from a
caller-supplied claim snapshot.

`process` accepts only a bounded `ScriptedTextReply` for that exact revision.
It runs the existing R27 local Quick/Extract/evidence preview outside a write
transaction, with no external transport. Immediately before a single atomic
receipt update, it revalidates the current source, exact revision, current
authorization, owner, token and expiration. No transaction spans computation.
The resulting canonical JSON, exact request fingerprint and local receipt
fingerprint are stored once in that processing row. Repeating the exact
settled request returns the stored receipt without revalidating even the local
preview. Different reply bytes do not replace a settled outcome. Logical
receipt content is bounded to 256 KiB each and 64 MiB total.

Content edits that put a source into R26's conflict quarantine also fence its
active leases; old settled results remain available only for private audit
storage and are excluded from eligible receipt reads. The explicit local
`fence_source` action requires the revoked source record with matching
numeric ID, alias and approval reference. It irreversibly disables further
intake/claims/reads for that mapping within this slice, even if an old
approval object is replayed. A separately reviewed remapping policy is needed
for re-enable or alias/approval changes. The caller must supply independently
verified rights; a local approval object is not proof of external consent.

`receipts` is bounded to 100 and returns only currently authorized,
non-conflicted, integrity-checked local outcomes. The original R27
non-consuming preview remains available only through the approved ready
source interface. No receipts are delivered or interpreted as actual provider
charges, and no raw scripted replies are stored. Hashes detect inconsistent
data; they are not signatures against an attacker with arbitrary DB write
access.

## Verification

Thirteen synthetic scenarios cover two real SQLite connections, expired
lease reclaim after close/reopen, stale token fencing, exact settled replay
without revalidation, conflicting reply refusal, atomic receipt failure
injection via a temporary SQLite trigger, source edit and permission revoke
during validation, settled-revision visibility fences, transactional v1
compatibility and malformed-v1 rejection, changed/tampered claims, bounded
stale/oversize input, receipt corruption and capacity. Existing R25-R27 and
legacy YouTube tests remain in the full suite. New/changed Python modules
compiled to AST and passed static mixed-script and credential-pattern checks.

Application runtime checks are still pending; repository AGENTS.md requires
constrained Docker, not host tests. The owner authorized free standard-hosted
CI on exact review branches. Reuse the existing workflow with actual resource
gate and pinned build; change only the branch trigger and guard to
`review/kf-r28-telegram-processing-20270101`. Master, other branches and server
configuration remain untouched. Record actual test/smoke/resource exit codes.

## Next real gate

This closes the local durable processing/receipt seam only after a green
isolated CI run. Local scripted validation has no external unknown-result
window, so a failed local transaction is safely reclaimable. For real model
requests, integrate the established shared OperationLedger and budget,
prepared/unknown/settled receipt reconciliation before crossing any provider
boundary, not this local receipt as a substitute. Retain revision/rights
checks before provider and publication actions, mixed-source evidence and
eligibility rules, authorization for actual acquisition and continuous 24-hour
observation. No paid calls, live acquisition or delivery were attempted.
