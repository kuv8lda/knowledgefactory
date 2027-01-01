# KF R25: offline Telegram source normalization (IMPLEMENTED, runtime pending)

Review branch: `review/kf-r25-telegram-normalization-20270101`, based on
R24 `3710ea538d1b68e9749fee30d8eaebed0967aeed` (304 tests passed in constrained
Docker; actual semantic API and 24 hours remain unverified).
Test-first snapshot `130e6984714f3413e3c4a29c2b52063f6bf857e0`.
No production database, credentials, personal archives, external calls or
server changes. No workflow changes or CI triggers were made for R25.

## What this slice implements

- A provider-specific stable source key and citation URL. Existing valid
  YouTube citations use the new factory without changes to the URL format.
  YouTube and RSS fetching, table schemas, leases and evidence IDs are unchanged.
- Single public-channel JSON envelope normalization, as described in Telegram's
  [official export schema](https://core.telegram.org/import-export#chat).
  The caller must independently verify the public alias and numeric channel ID
  mapping. The optional alias in an export must match it. No API is called
  to verify aliases and the local parser does not imply consent to publish.
- Stable key `telegram:<channel_id>:<message_id>` independent of alias or text
  revision. Citation URL uses the verified, normalized public alias and
  original message ID. A changed text produces a separate exact UTF-8 SHA-256
  revision. Timestamp comes from `date_unixtime` in UTC, not the ambiguous local
  display date and not fabricated video cue times.
- Visible plain or rich message text only. Service messages and attachments
  without text are omitted. No sender, path, hidden hyperlink target or other
  non-text metadata is retained. The module does not claim to anonymize text
  that itself contains personal information and does not send anything.
- Bounded input: 8 MiB, 20,000 records, 128 KiB visible text/message. Identical
  repeated records collapse; conflicting duplicates and malformed JSON,
  ambiguous time, unknown envelope, invalid public alias or unparseable text
  reject the complete import without partial results.

Important limitation: the official schema states that public channel and group
exports include only the exporting user's own messages. This narrow importer is
useful for permitted/supplied channel messages, not a way to continuously read
hundreds of third-party channels. It neither requests access nor bypasses
Telegram restrictions. An independently authorized official input path is a
separate future task.

## Verification

All four modified/new Python files compiled to AST and passed static
mixed-script, credential-pattern and conflict-marker checks. The tests were
created in the first review commit before implementation. Synthetic fixtures
cover public/plain/rich text, ignored metadata, stable keys, exact hashes,
conflicting duplicates, private scope, malformed dates/text/JSON, size limits,
and the existing YouTube digest citation format.

Application tests have not run here: local cloud environment lacks Docker, and
repository AGENTS.md requires isolated Docker for all application tests. Neither
a RED nor a GREEN runtime result is claimed for R25.

## Existing seam for further implementation

`parse_public_channel_export(bytes, verified_public_username=...)` returns
immutable normalized records and performs no filesystem/network/database I/O.
The only current pipeline integration is the existing YouTube digest link
factory, with its valid URL format preserved. The parser does **not** enqueue,
extract, summarize or publish Telegram messages.

A subsequent reviewed migration must introduce provider-aware source/revision
records before connecting the worker. Currently the queue ID and ingest worker
assume YouTube, and the digest and proof-time model assume video cue intervals.
Do not invent video IDs or video time offsets for text posts. Preserve old
YouTube queue IDs, evidence keys, foreign keys, receipts and restore fences;
keep message publication timestamp and text evidence offsets separate. Test
mixed-source deduplication, edited messages, stale revisions, citation URLs,
provider budgets and publication eligibility in isolated fixture databases
before expanding the worker.

## Pending one-run acceptance plan

The R25 review branch inherits R22's exact-branch CI guard. Push triggers remain
restricted to R22, and no CI was launched by these commits. The default-branch
workflow stays untouched. For R25 acceptance, obtain approval to use one of:

1. Existing authorized isolated Docker host, fresh checkout of R25 at its exact
   verified commit, standard `scripts/check_snapshot.py`, locked Docker build,
   then `scripts/check_offline.sh` (2 GiB/1 CPU/4 GiB actual swap/network none).
   The separate short dry worker probe is also available on this branch.
   Run the new targeted tests with the same limits; retain all exit codes.
   Never mount production data or any credentials.
2. A review-only edit of the already existing Personal offline acceptance
   workflow on **R25 only**, restoring a manual-only `workflow_dispatch` event
   and exact R25 review ref guard. Keep standard public-hosted runner, pinned
   checkout, contents:read, no persisted credentials, temporary swap provision
   and cleanup, actual resource gate, full tests and dry worker probe. No push
   trigger or deployment. After reviewing the exact final commit, dispatch once
   and obtain the run and job logs. Standard GitHub-hosted runners for public
   repositories are free per [GitHub billing](https://docs.github.com/en/actions/concepts/billing-and-usage).
   This edit/dispatch has not been made.

Do not claim Telegram ingress complete from parser acceptance alone.
