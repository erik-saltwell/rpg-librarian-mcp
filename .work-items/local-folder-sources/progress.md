# Adding local folders as sources: progress

## Status (2026-12-12)

All four phases are implemented and verified on the branch `local-folder-sources`,
developed in a separate worktree so the production checkout stayed on `main`. `mouse`
is **not registered in production**, by Erik's choice. No catalog migration is
needed. The only production-visible change on merge is the renamed receipt fields in
Brendan's nightly runs and in `library-stats.md`.

## Changes from the plan or intent

- **Proof store.** In-place hashes are kept in the source journal's `sync_content`,
  not in `imports/local-hashes.sqlite3`. That cache's signature uses device number,
  inode and ctime, which aren't stable across removable-drive remounts.
  intent.md is updated to match.
- **Drive errors are `UsageError`s** (`SourceUnavailable`). In a sync run they mark
  the source `failed` and are emailed with their message. At the CLI they print a
  clean `error:` line instead of a traceback.
- An admitted file with no same-size candidate isn't hashed while matching. It's
  hashed once just before copying. So a new file is read twice: once to hash, once
  to copy. That matches the acceptance condition.

## Verification performed

- `ruff check`, `ruff format` and `ty check` (with the project venv) all pass.
- **End-to-end harness** (`scratchpad/tests/e2e.py`). It runs against the worktree
  code with emails captured and the batch pipeline replaced by quick-dedupe plus
  scan.
  - In-place source, run 1: the owned file is recognized, the new file is
    published to `inbox/mouse/` and tagged `mouse`, `imports/cache/mouse` is never
    created, and dotfiles, a dot-folder and a symlink are skipped. The source folder
    is unchanged.
  - Run 2: one catalog-side hash links the just-published copy. The source isn't
    re-read.
  - Quiet night: no hashing at all.
  - Adding a file: only that file is hashed and copied.
  - The same provider forced through the staged (OneDrive) path stages through the
    cache and publishes correctly with the renamed counters.
  - A missing folder and a wrong drive each mark the source `failed` and send a
    failure email whose text names the reason.
  - Re-registering re-pins the source and keeps its journal.
- **Real filesystems** (unmodified code, scratch catalog):
  - The SSD registers as UUID `6E1D-D2F6` (exFAT).
  - `doctor` lists 49,387 eligible files in about 2 s.
  - A root-filesystem folder, a tmpfs folder and a wrong UUID are each refused with
    a clear error. `auth` is refused for local sources.
- **Stats report** rendered (read only) from production's real receipts: Brendan's
  history displays correctly under the new column names, and the Requests and
  Retries columns appear only for OneDrive sources.

## Remaining

- After merge: check the first nightly `brendan` receipt and `library-stats.md`
  with the new field names.
- When Erik is ready:
  - Run the one-time load first (copy into `inbox/mouse/`, then `process-batch.zsh`).
  - Then `sync-source add mouse --provider local --path
    "/media/eriksalt/Extreme SSD/torrents/complete"`.
  - Optionally run `sync-sources --source mouse --max-seconds 36000` by hand once,
    since the first run hashes every file that has a same-size library copy
    (roughly 49k files on the SSD plus their library copies over SMB).

## Fixed: library hashes lost on remount

Production receipts show Brendan's quiet nights re-hashing about 30,800 library
files (about 320 GB over SMB, about an hour) on 2026-12-08, 12-09 and 12-12, even
though `ownership_reused` was 31,331.

**Diagnosed 2026-12-12.** I sampled 25 library entries in
`imports/local-hashes.sqlite3` and compared them with `stat` now. In 6 of them the
only field that changed was the device number (for example 133 → 55). Inode, size,
mtime and ctime were all unchanged. `/phinneas/rpg` is an autofs-managed CIFS mount
(`serverino`), and each remount gets a new anonymous device number. So
`Ownership.confirm` and `digest` (signature `[dev, ino, size, mtime_ns, ctime_ns]`)
treat every library file as changed after a remount and re-hash it over SMB.

**Effect on `mouse`.** Its quiet nights confirm its library copies through the same
path. My quiet-night test ran on tmpfs, where signatures stay stable, so it didn't
show this. With about 49k bindings, a quiet `mouse` night after a remount could
re-hash hundreds of GB and run out of its 2-hour budget. The first acceptance
condition and "Incremental efficiency" were therefore not met on the library side
until this fix.

**Fixed 2026-12-12, at Erik's request.** `ownership.same_file` compares saved
signatures without the device number. It's used by the digest cache, binding
confirmation, and the binding-refresh check in `classify`. Existing cache rows stay
valid, with no migration and no re-hash.

**Verified:**
- Read-only check against production's cache: of 33,751 cached library files,
  30,785 still matched under the old rule and 33,750 under the new one. The last one
  is a file that no longer exists. No signature differed in anything other than the
  device number.
- Simulated remount (`scratchpad/tests/remount.py`): every cached entry given a
  different device number caused 0 re-hashes. A changed size or mtime still
  invalidates the cache.
- The full end-to-end suite, ruff and ty pass again.

## Test coverage limits

- In the end-to-end harness, the drive check was faked. The real SSD was exercised
  only through `add` and `doctor`, with no full sync and no copy from exFAT.
- The batch pipeline was quick-dedupe plus scan. Filing and reorganize didn't run;
  that code is unchanged.
- The staged path was exercised through a `LocalFolderProvider` subclass with
  `in_place = False`, not through `OneDriveProvider` itself.
