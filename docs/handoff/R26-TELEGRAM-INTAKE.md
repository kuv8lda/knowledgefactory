# KF R26: durable offline Telegram intake sidecar (runtime gate pending)

Base: R25 `ea989dea0840258130e26de821610a29400b217b`, 340 isolated Docker
tests passed ([run 53166200948](https://github.com/kuv8lda/knowledgefactory/actions/runs/53166200948)).
Test-first snapshot `5758118f94563f58f25d2970ce038fa8760c1b3c`.
This review does not modify the existing queue schema, YouTube/RSS path, live
worker, providers, VPS or delivery. It is not continuous Telegram acquisition.

## Scope

`TelegramIntakeStore` implements a durable, local staging path for the R25
normalized public-channel text records. It uses its own private, versioned
SQLite file (application ID KFTG, schema version 1) and refuses an existing
foreign/legacy database. No migration of the existing KF queue is attempted,
because its IDs, cues, proofs, digest and leases are still YouTube-specific.

Caller supplies one trusted `ApprovedTelegramSource` record with independently
verified channel ID, public username, explicit offline-text scope and a
non-secret approval-record reference. The adapter verifies the export's ID
against that record and requires the same authorization when importing or
reading the existing staged source. The authorization must be verified
externally; the object is not proof of consent or credentials. Changed alias
or approval reference and revoked/denied scope fail closed pending separate
review. No real account data is loaded or inferred.

Behavior:

- Atomic bounded import: R25 limits plus sidecar capacity of 50,000 message
  keys, 100,000 immutable text revisions and 64 MiB total logical UTF-8 text.
  Capacity or timestamp conflicts roll back the entire incoming transaction.
- Provider numeric channel/message keys are stable; exact repeated revisions
  collapse across restart. Identical texts in different channels remain
  separate source records. Text revision hashes remain exact.
- Distinct revisions of the same message are both preserved, but the message
  becomes conflicted and cannot be returned as ready. Import order is not
  treated as edit chronology. Automatic conflict resolution is intentionally
  out of scope.
- `ready_sources(approval=..., limit=...)` returns at most 1,000 immutable
  authorized normalized records, in deterministic ID order, with hash
  revalidation, canonical Telegram citation URL and original publication UTC.
  This is a non-consuming staging seam, not a processing lease, model call,
  digest or actual delivery. The status projection contains only counts.
- Directory and file permissions are private and owner-restricted; symlink and
  foreign DB inputs are rejected. SQLite uses foreign keys and synchronous FULL.
  No credential, Telegram login, private archive or live network is involved.

## Tests and limits

Sixteen synthetic regression cases cover atomic imports, duplicate replay after
reopen, exact source hash/time, independent same-text messages in different
channels, revision conflict quarantine, wrong or changed approval, revocation,
wrong channel, timestamp mismatch rollback, message/revision/text capacities,
private file/directory and foreign database protection, bounded ready reads,
corrupted revision hashes, and the unchanged YouTube queue. New Python files
passed AST, mixed-script and credential-pattern static checks. Application tests
must run in constrained Docker as required by AGENTS.md; local host did not
substitute for Docker.

An official Telegram Desktop export of a public channel contains only the
requesting user's own posts according to the
[official Chat schema](https://core.telegram.org/import-export#chat).
This intake receives authorized local records; it does not acquire third-party
history or monitor hundreds of channels.

## Acceptance and next seam

The owner authorized free standard-hosted CI on exact review branches only.
Set the inherited workflow trigger and guard to
`review/kf-r26-telegram-intake-20270101` only, retain manual dispatch, contents
read, pinned checkout, actual resource gate, temporary swap cleanup, full
pytest/Ruff/mypy/installed wheel smoke and short dry probe. The default and
other review branches must remain unchanged. Record the exact commit, run,
job, image, limits and exit codes.

Even after a passing gate, do not claim end-to-end Telegram pipeline. A
subsequent reviewed worker interface must handle source-type-aware intake
and textual evidence offsets, durable processing leases, revision conflicts,
mixed-source proof and publication eligibility. Keep old queue IDs, evidence,
receipts and tasks compatible; no fake video ID or fabricated time interval.
Actual acquisition rights for third-party channels, source quality, and a
continuous 24-hour observation remain separate gates.
