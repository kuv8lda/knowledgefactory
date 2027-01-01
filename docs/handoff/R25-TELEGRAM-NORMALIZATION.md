# KF R25: offline Telegram source normalization (initial CI passed, identity fence followup)

Review branch: `review/kf-r25-telegram-normalization-20270101`, based on
R24 `3710ea538d1b68e9749fee30d8eaebed0967aeed` (304 tests passed in constrained
Docker; actual semantic API and 24 hours remain unverified).
Test-first snapshot `130e6984714f3413e3c4a29c2b52063f6bf857e0`.
No production database, credentials, personal archives, external API calls or
server changes. The owner separately authorized branch-scoped free CI; it now
runs automatically only on this exact R25 review branch.

## What this slice implements

- A provider-specific stable source key and citation URL. Existing valid
  YouTube citations use the new factory without changes to the URL format.
  YouTube and RSS fetching, table schemas, leases and evidence IDs are unchanged.
- Single public-channel JSON envelope normalization, as described in Telegram's
  [official export schema](https://core.telegram.org/import-export#chat).
  The caller must supply the independently verified numeric channel ID and
  public alias from one source record. The exported channel ID must match it,
  even when the export omits the alias. Any supplied export alias must also match. No API is called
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

Local cloud environment lacks Docker; no application tests were run on the
host. On the first standard-hosted isolated CI run, exact commit
`7d4a7a7bb615323b78513193582338da3bc977a7`, [run 53165292701](https://github.com/kuv8lda/knowledgefactory/actions/runs/53165292701),
338 tests passed in 26.57s; snapshot, actual CPU/RAM/swap/network gate,
Ruff, mypy (47 files), wheel smoke and 20-second dry worker probe passed.
The independently identified channel-ID mismatch concern was then fixed with
two additional synthetic cases (missing/present verified alias). A separate
runtime check of this followup is pending.

## Existing seam for further implementation

`parse_public_channel_export(bytes, verified_channel_id=..., verified_public_username=...)` returns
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

## Acceptance of the independent identity-fence followup

One free standard-hosted CI run on the exact R25 review branch is authorized.
The inherited branch-specific CI trigger and strict resource gate now point at
R25 only; they are otherwise unchanged. The production/default branch remains
unchanged. Test-first and parser edits were staged without triggering CI before
one fast-forward promotion. Confirm exact head, one successful run, all pytest
(including mismatch cases), snapshot, actual cgroup/swap/network gate, Ruff,
mypy, wheel smoke, zero-budget short worker probe and swap cleanup. A 20-second
dry check is not a continuous 24-hour test and scripted fixtures do not verify
a real Telegram acquisition service.

Do not claim Telegram ingress complete from parser acceptance alone.
