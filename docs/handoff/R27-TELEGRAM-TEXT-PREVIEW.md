# KF R27: bounded intake-to-text-evidence preview (runtime gate pending)

Base R26: `e568792726693b048940227c2ef519c74b4e518d`, 356 isolated Docker
tests passed ([run 53167833240](https://github.com/kuv8lda/knowledgefactory/actions/runs/53167833240)).
Test-first snapshot `e7159c1b7c919223aee180da5c3cb09238b9e034`.
No existing queue migration, credentials, real channel data, paid model calls,
live worker changes, publication or VPS deployment.

## Implemented offline path

The single `preview_ready_texts` adapter reads the existing R26 sidecar through
its authorized, bounded, hash-checked `ready_sources` interface. It accepts a
finite mapping of revision-bound scripted Quick/Extract JSON replies for that
authorized page only. No transport callable is accepted. There is no separate
database or duplicate extraction storage.

- At most 32 approved ready sources and one whole original text <=7,000 UTF-8
  bytes per source; Quick/Extract JSON responses are bounded to 4,096/24,000
  bytes. Missing, stale, oversized or out-of-scope input cannot advance.
- Quick uses the actual existing `QuickAnnotation` strict model. The text
  mechanism model inherits the actual `Mechanism` validators, overriding only
  quotation fields with exact text character coordinates. The legacy video
  Mechanism schema, Quick/Extract prompt, database and request identities are
  unchanged. Existing video verifier code was preserved byte-for-byte; the
  text-offset verifier was appended.
- A textual proof requires the exact source substring at its explicit Unicode
  code-point interval. Cut tokens (including signs on numeric tokens),
  omitted nearby negation, wrong boundaries, invented quote text and video
  timestamps are rejected. There is no fuzzy proof or fabricated cue time.
  The existing numeric-detail guard and the opinion/correlation rejection
  apply to validated cards. A rejected candidate quarantines the entire
  source result, including otherwise valid siblings.
- Each returned card is keyed by stable provider source, exact revision and
  extractor version, with the validated canonical payload and citations
  carrying the original public URL, original publication UTC, revision hash
  and exact text span. Exact duplicate cards collapse; conflicting payloads
  for one mechanism ID quarantine the source. Reopening the sidecar and
  repeating the same preview is non-consuming and deterministic.

This is a real offline integration of staged text through reused validation
and evidence logic. Scripted replies are test data, not live inference or a
test of model quality. It is not a paid processing worker, durable processing
lease, source acquisition service, production digest or delivery job.

## Verification

Sixteen synthetic regression cases cover the real sidecar page through Quick,
Extract and source-aware citations, foreign/altered/negation/numeric or
timestamp evidence, strict JSON and bounds, stale/missing replies, conflict
and authorization, repeated offsets, duplicate/conflicting candidates, restart
and unchanged legacy YouTube queue/citations. New code was compiled to AST and
checked for mixed-script identifiers and credential patterns. Application
tests remain pending constrained Docker per AGENTS.md; no local-host substitute.

The owner authorized ordinary free CI on exact review branches. Keep the
existing workflow with its strict actual-resource gate, pinned checkout,
read-only token scope, private temp swap cleanup, full suite and short dry
worker probe; set trigger and branch guard only to
`review/kf-r27-telegram-text-preview-20270101`. Master and other review
branches remain unchanged. Record the exact run, job, image, limits, and exit
codes. The 20-second dry probe does not establish a continuous 24-hour pilot.

## Remaining production contract

Actual Quick/Extract execution still depends on the video SQLite cue/lease
model and shared OperationLedger. Before authorizing a live text provider,
review source-aware durable claims and revision versioning, shared budget and
unknown-receipt fencing, text chunking with offsets, and mixed-source
eligibility/digest rules. No provider billing bypass or synthetic video IDs.
The independent authorization record must remain valid at each external
processing decision. Telegram Desktop public-channel exports cannot supply
arbitrary third-party subscriber history according to the
[official Chat schema](https://core.telegram.org/import-export#chat).
