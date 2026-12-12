# Adding local folders as sources: plan

Read [intent.md](intent.md) (including the quality rubric) and
[evaluations.md](evaluations.md) first.

Scope for this round (2026-12-12): build and verify everything, but do **not**
register `mouse` in production yet. Erik registers it when ready. This feature needs
no catalog migration: source journals live in `imports/<source>.sqlite3` and are
created on first use.

## Code inspected

- `sync/providers.py`: the `Provider` protocol, `OneDriveProvider`, `PROVIDERS`,
  `open_provider`. The OneDrive listing already drops `is_filtered` path parts,
  including dotfiles.
- `sync/ingestion.py`:
  - `classify` hashes an unmatched file (via `download`) only when
    `ownership.has_candidates(size)`.
  - `publish` stages every admitted file into `imports/cache/<name>` and then
    copies it from there into `inbox/<name>/`.
- `sync/ownership.py`: `Ownership.digest` is keyed by a signature that includes
  `st_dev`, inode and ctime.
- `sync/runner.py`:
  - `process_source` checks the source's identity against its journal.
  - `run` initialises the per-source result counters and orders sources by name, so
    `brendan` runs before `mouse`.
  - Failures that aren't retryable become `failed` and are emailed by
    `notifications.failures`.
- `sync/registry.py` and `commands/sync_sources.py`: registration and the CLI. Only
  `onedrive` is supported today.
- `services/library_stats.py`: `COLUMNS` reads the OneDrive-named receipt fields.
- The real folder: exFAT, UUID `6E1D-D2F6`, mounted at `/media/eriksalt/Extreme SSD`,
  with 49,393 files under `torrents/complete`, including macOS `._*` files.

## Design decisions made while planning

- **Remote identity** is the file's path relative to the source folder. **Version**
  is a hash of size and `mtime_ns`. Not `st_dev` or inode: those can change when a
  USB drive is remounted, and ctime changes on renames.
- **In-place proof cache.** The intent said to reuse `local-hashes.sqlite3`. Its
  signature includes `st_dev` and ctime, which aren't stable across remounts of a
  removable drive, so every remount would force a full re-hash. Instead, in-place
  hashes go into the engine's own per-source proof table, `sync_content`, keyed by
  (relative path, size and mtime version). This is the proof store Brendan's source
  already uses, so the "Same as Brendan" quality improves slightly. Publication
  still verifies each copy's hash, so a content change without an mtime change is
  caught at copy time.
- **Engine capability.** The provider has `in_place = True` and implements
  `path(item)` and `hash(item)`.
  - `Ingestion.prove` hashes in place instead of downloading.
  - `publish` skips staging and the cache-size checks for in-place providers, hashes
    any admitted file not yet proven, re-validates, and copies straight from the
    source path.
  - All other publication steps stay unchanged: the partial-file hash check,
    no-replace rename, fsync, and the conflict handling.
- **Drive pin.** At registration, the folder must be on a mounted filesystem that
  isn't `/`, and its `findmnt` UUID is recorded as `filesystem_uuid`. On every open,
  the provider fails with a `RuntimeError` subclass (not retryable, so it's
  `failed` and emailed) when:
  - the folder is missing,
  - it's on `/`,
  - the filesystem has no UUID, or
  - the UUID differs.
  `filesystem_uuid` is excluded from the journal identity check, so re-registering
  the same path on a replaced drive re-pins it instead of being refused.
- **Filtering.** The local listing skips `is_filtered` names (dotfiles, `.trash`)
  and symlinks, exactly as the OneDrive listing filters path parts.

## Phases

### 1. Local-folder provider and registration
- [x] `LocalFolderProvider` in `sync/providers.py`:
  - drive check at open,
  - `observe` (walk, skipping filtered names and symlinks, checking the time
    budget),
  - `validate` (regular file, same size and version),
  - `hash`, `path`, `download` (verified copy, for completeness), `close`.
  - Register it as `local` in `PROVIDERS`.
- [x] `filesystem_identity(path)` helper using `findmnt --json`.
- [x] `Registry.add_local`. CLI: `--provider local --path PATH` on `sync-source add`.
  `auth` is refused for local sources. `doctor` works unchanged.
- [x] Runner: exclude `filesystem_uuid` from the identity check.

**Verify:** add a local source against a temporary folder and against the real SSD
(on a scratch catalog). Check that `doctor` lists the files, and that it is refused
for a temporary folder on `/` and for a UUID mismatch.

### 2. Engine: hash in place, copy once
- [x] `Ingestion.prove(item)`: proof first, otherwise hash in place or download.
  Record in `sync_content` and count it.
- [x] `classify` uses `prove`.
- [x] `publish` takes the in-place path described above.
- [x] Don't create or clean the cache directory for in-place providers.

**Verify:** an end-to-end `sync-sources --source <local>` on a scratch catalog, inbox
and library. New files are published and processed with the right source tag. A
second run reads no contents. Owned and trashed content is recognized.
`imports/cache/<name>` is never written.

### 3. One reporting vocabulary
- [x] Rename the receipt fields:
  - `observed` → `seen`
  - `downloaded_*` → `fetched_*` (downloads for OneDrive, copies for local)
  - `local_hashed_*` → `hashed_*` (library candidates plus in-place source hashes)
  - `pending` → `new_files`, and `pending_so_far` → `new_so_far`
- [x] Add `provider` to each source result.
- [x] `library_stats`:
  - shared columns, plus "Requests" and "Retries" only for OneDrive sources,
  - a mapping from the old field names so history stays readable,
  - neutral footnote text.

**Verify:** render the stats report against production's existing receipts (read
only) and against a local-source receipt.

### 4. Docs and handoff
- [x] Update the README sync section and PRODUCTION-LAYOUT.md (local sources, the
  drive pin, how to register `mouse`).
- [x] Lint, ty and the migration check pass. Commit when asked.
- [ ] Production: no catalog migration is needed. Confirm the first nightly
  `brendan` run with the new receipt vocabulary.
