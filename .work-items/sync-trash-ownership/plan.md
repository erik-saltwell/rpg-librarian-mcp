# Plan: recognize trashed and cleared content in source sync

## Problem and evidence (2026-11-17)

- Brendan sync runs since 2026-10-29 stop at `manual_required` with ~442-454
  pending against a threshold of 100.
- All 442 repeat files have proofs (`sync_content` hashes). For every one, the
  only live catalog rows with the same sha256 and size are under
  `.trash/` in the library root (378 with a `discard` row, 31 `superseded`, the
  rest `duplicate`/`unfiled` rows inside trash).
- `Ownership.inspect_file` rejects any path with a filtered part, including
  `.trash`, so `match()` never confirms these. quick-dedupe deliberately keeps
  trash rows in its hash join (see `commands/scan.py` docstring), so it trashes
  the republished copies. Two manual runs (2026-11-17) reproduced this: 442
  published, 442 trashed, 0 survivors, ownership unchanged for the 442.
- `clean` deletes trash files *and* their catalog rows (`commands/clean.py`
  `_purge`), and nothing records the deleted hashes. After `clean`, neither sync
  nor quick-dedupe would recognize the content and it would be filed again.

## Approach

Catalog-only recognition (no disk read of trash bytes), consistent with
quick-dedupe's rule:

- A remote file whose sha256+size matches a library row under `.trash/` that
  is not missing and is not an original-less duplicate is *declined*: owned for
  sync purposes, never pending.
- `clean` records each purged hash in a new `cleared_content` catalog table
  (sha256 PK, size, disposition, last path, cleared_at). A remote file whose
  sha256+size is in `cleared_content` is also declined.
- Live library/inbox matches keep priority; a non-trash row that fails disk
  verification still stays pending.

## Steps

- [x] Migration 0008 + `ClearedContent` model.
- [x] `clean._purge` writes `cleared_content` rows before deleting file rows
      (skipped in dry run, which never purges).
- [x] `Ownership.declined(digest, size)` (trash rows, then `cleared_content`,
      tolerating a catalog that has not yet migrated); `has_candidates` also
      counts declined sizes so proof-less items get hashed.
- [x] `Ingestion.classify` falls back to `declined` and stores the binding with
      the `DECLINED` signature; `confirm()` re-validates such bindings by catalog
      lookup rather than disk.
- [x] Verification: ruff, ty, then a classification run against a copy of the
      production catalog/journal with no provider downloads expected
      (pending should drop from 442 to 0); disposable `clean` check that a purged
      row lands in `cleared_content` and is still declined.

## Phase 2: quick-dedupe consults cleared content (2026-11-17)

User asked to add the duplicate-check side after reviewing phase 1.

- [x] `REJECTED_DISPOSITIONS = ("discard", "superseded")` in
      `model/ClearedContent.py`, shared by sync and quick-dedupe. `duplicate`
      records (spare copies of kept content) never block recovery; the sync's
      earlier `!= 'duplicate'` rule was narrowed to this set.
- [x] `clean` records a pack member's *pack* disposition (members keep their own
      `unfiled` value). On production data this turned the 33 discarded-pack
      members from `unfiled` to `discard`.
- [x] quick-dedupe loads rejected `cleared_content` (when the table exists) into
      its size prefilter. An incoming file with no live original whose hash and
      size match is re-recorded with the cleared disposition (no
      `duplicate_of_id`) and moved to that trash bucket; stat `cleared`, shown in
      batch output as "previously cleared". Duplicate handling is unchanged and
      shares the same `_trash` helper.

Verification:
- Throwaway library (init/add-source/scan/update-product/reorganize/clean/
  quick-dedupe CLI): a cleared discarded file re-dropped went to
  `.trash/discarded/` (dry run printed `CLEARED`); a copy of a kept file still
  went to duplicates; a rerun of reorganize moved nothing; a discarded pack's
  members were recorded as `discard`, and a re-dropped tile was re-trashed; a
  kept file removed from the library came back as a survivor even though a
  `duplicate` clean record existed for its bytes.
- Ownership on a minimal catalog: discard/superseded clean records declined;
  duplicate/unfiled records and unknown bytes not declined.
- Production copy: 0 pending before and after purging the 1,773 trash rows;
  cleared records discard 410, superseded 31.
- ruff format/check, ty, and the existing pytest suite pass.

## Out of scope / follow-up

- `scan` itself does not consult `cleared_content`; files that bypass
  quick-dedupe (only `scan` run by hand on an inbox) are still treated as new.
  The batch pipeline always runs quick-dedupe first.

## Verification (2026-11-17)

Copies of the production catalog and Brendan journal (catalog rebound to the
copy), classifying the 454 remote files from run `20261117T110030Z-d51d9cfdd0b9`:

- Incremental: 454 owned, 442 declined, 0 pending, 0 downloads, 0 local hashing.
- Second run reuses all 454 bindings; forced full reconcile also 0 pending.
- `_purge` (catalog side of `clean`, run directly so no NAS trash was deleted)
  on the 1,773 trash rows for those hashes: migration 0008 applied, 441
  `cleared_content` rows (two remote files share one hash) labelled discard 377 /
  superseded 31 / unfiled 33; afterwards reuse and full reconcile both 0 pending.
- First purge attempt exposed that the last-deleted copy's disposition won
  (all `duplicate`); fixed with a deliberateness rank, then re-verified.
- `ruff format`, `ruff check`, `ty check`, and the existing pytest suite pass.
  No unit tests added (workflow policy).

Not yet observed: a live nightly run. Production executes from this repo's
`.venv`; the next `rpg-librarian-sync.timer` run applies migration 0008 at
start-up (`sync/runner.py` `validate_inbox` opens a migrating `session_scope`)
and should finish `completed` with ~442 declined and no `manual_required`.
Rollback after 0008 is stamped requires `alembic downgrade 0007` before
reverting the code.

Follow-up fix after review: `cleared_content` rows whose best disposition is
`duplicate` (spare copies of kept files) are not treated as declined, so a kept
file that later goes missing can still be recovered from a source. Trash-row
matching is unchanged (mirrors quick-dedupe). Lint and types re-checked; the
442 are unaffected (no duplicate-ranked records among them).
