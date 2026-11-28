# Inbox decisions: routing, confirmation and persistence

The SPA's inbox decisions use `interfaces/spa/src/inbox-actions.ts`. Each plugin card goes to
its own JSON handler. New plugins may declare a confined `/plugins/.../{id}` action URL;
unknown sources without a handler must fail instead of falling through to World Model IDs.
The World Model uses `/reviews/{id}` explicitly; its old `/ui/reviews/{id}` card URL is an
HTML/form endpoint for the legacy UI. IDs are scoped to their source, not globally unique.

HTTP 200 alone does not establish success. JSON `ok: false`, `error`, HTTP failures and invalid
JSON responses raise a visible error. Only successful decisions refresh the queue. Failed
memory answers retain their text, and pending forms/buttons are disabled against repeat clicks.
World Model/Curator failures return useful HTTP errors as well as explanations.

World Model accepts commit the review status and knowledge/relationship/duplicate effects in
one immediate SQLite transaction. Invalid payloads or failed writes leave the review pending
and roll back partial changes. Repeated unmodified accepts/rejects are idempotent; conflicting
decisions return 409. Optional vector updates happen after SQL commits and do not turn a
successful persisted decision into an apparent failure. Duplicate plans are recomputed within
the same transaction; knowledge, links, event ownership and entity removal move together.

## Native Curator backup ownership

Curator must save the original note under `data/curator_backups` before changing a note.
The native service's user must be able to write that tree. Docker-created root-owned backup
directories can otherwise make valid approvals fail while leaving proposals pending.

The 2026-11-28 repair copied all 653 existing backup files into a user-owned tree and verified
their SHA256 hashes before switching the active directory. The original root-owned tree is
preserved beside it as `curator_backups.legacy-docker-*`. Local migration metadata is in
`data/curator_backup_migration.json`; no backup content belongs in Git. The switch is performed
while Orion is stopped, followed by a disposable backup-write check. Never bypass the backup
step or approve real pending edits just to test permissions.

## Verification

```bash
.venv/bin/python -m pytest -q tests/test_inbox_decisions.py
cd interfaces/spa
pnpm test
pnpm build
```

Fixtures use temporary databases/vaults and mock Calendar writes. Coverage includes all current
source routes, source-ID collisions, false-success responses, knowledge/relationship persistence,
duplicate merge/discard, rollback after a failed status write, concurrent/repeated accepts,
edited payloads, Curator backup success/failure, and Model Scout/Chronos acceptance through
their real handlers. Live checks inspect pending items without accepting them. Maintainer
implementation approval stays intentionally paused; inbox correctness must not bypass it.

## Repeated duplicate-note findings

The nightly Conductor previously proposed identical entity groups every night, ignoring both
pending cards and previous "Keep both" decisions. On 2026-11-28, ten pending cards represented
only three previously rejected groups. Seven legacy trash entries also remained in the index;
two current pairs included a moved note's obsolete indexed path.

Duplicate proposals now have a normalized entity-ID key. An immediate transaction suppresses
another pending or already-reviewed group, including reordered IDs. New group membership can
produce a new finding. Reconciliation backfills old keys, collapses pending copies and respects
historical decisions. Automatically closed cards retain their payload/history and carry an
explicit `resolution_reason` and timestamp; they are not represented as accepted merges.
Ordinary review resolution still requires the owner's decision.

Legacy `.trash`, `.obsidian` and `.git` note entries are excluded from duplicate candidates,
including Windows path separators and case variants. When the configured vault is available,
confirmed-missing file-backed notes are excluded too. Unknown/external sources and filesystem
access errors are not treated as confirmed deletion. This changes which findings are proposed;
it does not delete indexed knowledge or alter vault files. Fresh vault ingestion already skips
hidden/trash folders. The nightly job runs reconciliation before proposing new duplicate groups.

Additional verification: `tests/test_duplicate_reviews.py` covers repeated scans, remembered
rejections, concurrent proposals, legacy queue reconciliation, new membership, trash/moved
paths and schema upgrades that preserve pending decisions.
