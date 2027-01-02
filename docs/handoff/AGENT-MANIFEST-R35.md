# R35: agent-supplied evidence references (review only)

This is a candidate contract, not a new running service. It does not change the
existing CLI, queue schema, heavy Personal pipeline, Telegram intake, access
settings, or VPS. It does not authorize an external request, paid operation,
storage of full source content, publishing, or sharing.

## What crosses the boundary

One strict UTF-8 JSON object, at most 128 KiB. Duplicate fields, unknown fields,
unbounded collections and invalid numeric constants are rejected. The envelope
has schema `agent-evidence-v1`, a run ID, generated-at UTC timestamp, research
question/purpose/type, public query and topic. It contains at most 64 source
references and 128 candidate cards, each with at most five evidence locators.

All strings and agent declarations are untrusted data. The review module never
executes commands, follows URLs, contacts a model, reads private memory, writes
an application database or grants rights.

| Field | Contract |
|---|---|
| Source identity | YouTube immutable video ID and canonical watch URL; GitHub lowercased owner/repository key and canonical repository URL; other web references use SHA-256 of exact canonical HTTPS URL (no query/fragment/userinfo). This is syntactic identity, not ownership or existence proof. |
| Source observation | UTC minute/second precision; publication date optional. Declared access is metadata only or content observed; neither means independently verified. |
| Version | Unversioned observation has no fabricated revision. Git commit has declared 40-hex commit; supplied text SHA-256 is only a declared digest. Store separately from the durable source key. |
| Rights | In this version the only allowed scope is `reference_only`. No raw document, transcript, copied quote, image, key or token field. This is a conservative envelope restriction, not a license grant or a secret scanner. |
| Card | Tool, method, claim or question; a short original paraphrase; declared subject reference; candidate status only. |
| Evidence locator | Metadata, section/path, or YouTube timestamp hint in integer milliseconds. A section or timestamp hint requires a declared content observation. An unversioned timestamp hint remains a hint, not a verified citation. |
| Review | A separate reviewer opens the permitted primary source, records exact revision/path/retrieval time and what is supported or contested. A documentation capability is not a measured runtime, cost, accuracy or availability result. |

A tool card is keyed to the canonical tool source, not a video mentioning it.
Evidence can reference any declared source. Duplicate IDs/references and
out-of-window relationships are blocked, but semantic duplicate detection is
not implemented. Source timestamps are declarations; no wall-clock attestation
or independent source retrieval is performed by this module.

## Compatibility with the existing research dossier

`parse_agent_manifest(bytes)` validates shape and binding only.
`project_research_request(manifest, deadline=...)` returns a real existing
`research.Request` for the owner to review. It does not call
`research.enqueue`, `kf research submit` or any external service.

The projection contains reference inventory only, all sources
`kind=other, access=unavailable, stance=context`. There is no source text,
quote, or claimed interpretation in it. Source IDs are derived from source
keys. `query_version=ae1:<manifest SHA-256>` binds the projection to the
canonical candidate envelope without embedding that envelope. The deadline
is explicit and the budget is zero. Keep the candidate envelope separately
in approved private storage; the existing dossier cannot reconstruct the
cards from the projection. No candidate becomes evidence-checked by import.

After owner review the existing local `kf research submit` can accept a
Request JSON from that preview. The current research worker checks a quote
only against supplied full primary text. A reference-only projected dossier
must therefore stay **partial** with zero paid operations, even when its
queue is finished. This is deliberate, not a failed extraction. The tests
exercise the real existing SQLite research code with synthetic temp files.

## One incremental migration, after the reference review pilot

1. One agent proposes bounded candidates; an independent reviewer checks
   selected claims using primary sources. Keep only authorized references,
   and record which claims are supported, narrowed or still unknown.
   Compare time, retained useful cards, reviewer minutes, and precision on
   the same 6–20 sources before scaling. No transcript access is assumed.
2. With a reviewed manifest and independently confirmed rights, add a
   separate local knowledge-store import for source identities, immutable
   source revisions, candidate cards, evidence locators, and review events.
   Replays are idempotent by exact IDs and hashes; conflicting content under
   an existing revision is rejected, not overwritten. New revisions and
   source withdrawal invalidate dependent current views. Keep old history
   with appropriate access, never treat a stale review as current.
3. Full or excerpt content, if ever retained, requires a separate trusted
   rights record scoped to source/revision, purpose, audience, expiry and
   allowed length, plus independent content/locator verification. The
   payload's declarations never provide that authority. Start with lexical
   search and bounded filtering, not another all-corpus embedding pass.
4. Run the existing F03 voluntary protocol with 2–4 people and 2–3 studies
   before adding a shared service. Required next gates: explicit per-project
   grants and authentication, export/revocation, version-bound review,
   independent reviewer identity, contested results, recovery, and tests
   for cross-user isolation. Keep private PDI, personal notes and complete
   profiles outside the shared store. Already downloaded copies cannot be
   guaranteed deleted.

This review does not install a user service or introduce a general import
API. There is no persistent manifest store beyond the proposed future
migration. The old KF pipeline remains available and the separately approved
R30 24-hour test is unaffected.
