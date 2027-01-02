# R37: bounded local reference search

Review-only local extension of R36. No schema migration, providers, new service,
shared access or permission to expose data. The existing private reference
store and review/withdrawal rules remain in force.

`LocalManifestStore.search(query="", topic=None, limit=20, after_card_id="")`
matches Unicode-case-folded literal substrings in the short candidate
statement, titles and canonical keys of bound source observations. The
optional topic filter matches existing manifest topics exactly after case
folding, including deduplicated cards associated with several manifests.
Topics are the existing topic labels, not a new tagging subsystem.

Hits report card ID, subject source title, candidate statement, bound source
keys and current local state (candidate or supported). A supported decision
is not independently verified evidence. Rejected, stale and withdrawn cards
are absent even when their previous review was supported. History is still
accessible through the unchanged separate owner-only method. No content or
rights are inferred from metadata.

The read takes one existing serialized local transaction and scans at
most 200 cards in ascending hash-key order, with one lookahead; result limit
is 1–100. The opaque cursor is the last scanned key, not the last hit. An empty
page may have a continuation. Restart after mutations; this is not snapshot
pagination. The bound is on card scans and returned results, not measured
latency or SQL work in a very large association table. Topic lookup uses the
existing manifest association, no index/migration was added. This is a
small pilot lexical reader, not semantic ranking or a general search engine.

Tests import 225 synthetic cards through the real R36 validator and SQLite
storage, visit all pages, check empty-page continuation and lifecycle,
Unicode and literal reference filtering, and validate bounded inputs.
No real user corpus, live source content or provider calls are used.
Next: a consented, local reference-only dataset with an explicit retention
policy, manual usefulness and retrieval-quality assessment before indexing
or a voluntary shared F03 pilot. The separately approved R30 24-hour test
is unaffected.
