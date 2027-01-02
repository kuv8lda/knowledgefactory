# R36: local agent-reference review store

Review-only, single local owner. No web API, authentication, user sharing,
provider calls, CLI changes, production migration or deployment. The existing
research and Personal databases and R30 24-hour test remain separate.

The new module accepts only the existing R35 strict reference-only envelope.
A trusted caller must explicitly approve reference retention for each import;
this does not establish a license or independently verify the source,
retrieval dates, version, statement, or evidence. The owner is responsible for
a dedicated private directory under trusted local ancestors. Symlink,
hard-linked, non-owner and group/world-accessible database files are rejected.
A dedicated SQLite application ID rejects unrelated databases; never pass
a production database path.

The store keeps normalized source identities, immutable observation payloads
and explicit card-to-observation bindings. Observation identity is the hash
of the exact declared metadata, and the same source/time must not conflict.
An observation is not the underlying content itself. A more recent declared
observation supersedes the older one conservatively even if its claimed
content version is unchanged. Out-of-order older arrivals cannot reinstate it.
UTC precision is normalized when detecting same-time conflicts.

Run IDs bind to exact canonical envelope hashes. Replays return the original
card IDs and cannot overwrite records. Exact card deduplication is by kind,
statement, subject observation and sorted evidence references, excluding local
agent IDs; no semantic paraphrase deduplication is claimed. Envelope metadata,
local-ID mappings, and review decisions persist. A source may be referenced
by multiple cards. Each import is atomic and only reference metadata and a
short candidate paraphrase are retained, never copied raw source text.

A local owner decision can mark a current card supported or rejected. This
is a recorded decision, not a proof or a publishing permission. Decisions are
append-only; a newer binding makes previous decisions stale, even if they are
still visible in the history. Withdrawal tombstones a source, invalidates all
dependent views, denies subsequent review/import for that source, and does
not authorize sharing the history. It is not physical deletion; separate
retention/deletion policy and backups are future gates.

The tests use synthetic examples in a temporary SQLite database under the
existing Docker-only offline acceptance. No user manifest is imported.
Future work: independent review provenance and withdrawal event metadata,
bounded search and export, consented F03 manual sharing with real participants.
No multi-user permissions or collaboration have been implemented.
