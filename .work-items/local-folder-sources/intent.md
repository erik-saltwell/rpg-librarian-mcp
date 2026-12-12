# Adding local folders as sources: intent

## Outcome

`sync-sources` can use a local folder as a registered source, alongside the existing
OneDrive provider. The first such source is `mouse`: the folder
`/media/eriksalt/Extreme SSD/torrents/complete`, which qbittorrent-nox fills with
completed torrent downloads. The existing nightly job processes `brendan` first and
then `mouse`. Once `mouse` files are in the inbox, they go through exactly the same
processing as Brendan's.

## Context

- RPG Librarian doesn't fetch, queue or manage torrents. That happens entirely
  outside this repo. From this repo's point of view, `mouse` is just a folder where
  completed files appear.
- The few thousand files from the initial torrent download are a one-time load,
  handled separately from this feature. Erik copies them into
  `/phinneas/rpg/inbox/mouse/` and runs `process-batch.zsh`. `mouse` is already a
  declared intake name in production, so those files are recorded with source
  `mouse`. Files this source publishes later land in the same inbox folder under the
  same name, so `export --source mouse` covers both.
- See [PRODUCTION-LAYOUT.md](../../PRODUCTION-LAYOUT.md) for the deployment and the
  nightly service.

## Expected behavior

1. **Registration.** `mouse` is registered as a sync source of the new local-folder
   kind and enabled. Registration records the filesystem UUID of the drive the
   folder is on (see Constraints). The nightly service already runs all
   enabled sources one after another, so no extra scheduling is needed.
2. **Discovery (efficient).** Each run lists the folder and reads each file's path,
   size and modified time. That nightly metadata walk is acceptable. File contents
   are read and hashed only for files that are new or changed since a previous run.
   Content already proven, or already matched as owned or rejected, is not re-read.
   Files are **hashed in place** on the SSD, never staged first. Hashes are kept as
   the source's proofs (`sync_content` in its journal), keyed by path, size and
   modification time, so re-checking an unchanged file costs only a metadata check.
   *Revised while planning on 2026-12-12:* the workshop said to reuse
   `imports/local-hashes.sqlite3`, but its signature includes the device number,
   inode and ctime. Those aren't stable across remounts of a removable drive, so
   every remount would force a full re-hash.
   Avoiding the walk itself, for example with qBittorrent hooks, its API or a change
   log, is out of scope.
3. **Duplicates and ownership.** A file counts as new only if its exact content
   (SHA-256 and size) isn't already owned by the catalog and isn't recorded as
   rejected (trashed or cleared). These are the same rules Brendan's sync uses today.
   Looser duplicates, such as other editions or re-zipped copies, are left to the
   existing pipeline.
4. **Admission.** New files are copied, never moved, **straight from the source
   folder** into `/phinneas/rpg/inbox/mouse/`, so qBittorrent can keep seeding the
   originals. They don't pass through the engine's private staging cache
   (`imports/cache`). The copy is verified against the file's proven SHA-256 as it is
   written. The
   existing per-source limits apply, including the 100-new-file limit that switches
   to manual import with a notification.
5. **Processing.** After copying, the same batch pipeline runs as for Brendan:
   quick-dedupe, scan, find-packs, enrich, filing, reorganize. Scan records these
   files with source `mouse`.
6. **Source changes.** As with Brendan's source, nothing done in the folder is
   applied to the library. Deleting a file there doesn't delete the library copy,
   and renaming or moving one doesn't re-file it. Changed content is evaluated as a
   new version.
7. **Reporting.** Sync receipts, the nightly email and the sync table in
   `library-stats.md` use one vocabulary that fits every source type: **seen** (files
   listed), **hashed** (files read to prove their content), **fetched** (bytes
   brought local: downloads for OneDrive, copies for a local folder), **new** (files
   found to be new) and **published** (files placed in the inbox). Details that only
   apply to one source type, such as OneDrive HTTP requests and retries, appear only
   for sources of that type. This also changes `brendan`'s reporting. Older receipts
   with the previous field names stay readable in the stats report through a mapping.

## Constraints

- **The drive isn't always mounted, so pin the source to the drive.**
  `/media/eriksalt/...` is a desktop automount of an external drive and may be
  missing at 03:00. Erik accepts this for now. Before doing anything else, each
  `mouse` run must find the folder on a mounted filesystem whose UUID matches the
  one recorded at registration. Otherwise it fails early and emails Erik, naming the
  reason: the folder is missing, it's on the root filesystem (a leftover empty mount
  point), or a different drive is mounted there. It must never treat a missing or
  wrong folder as "no new files". The check runs inside the application, not as a
  systemd `ExecStartPre`, because a systemd preflight failure sends no email. If the
  SSD is ever reformatted or replaced, the source fails this way until it's
  re-registered. That's intended.
- **Only finished downloads.** qBittorrent writes into `complete` only when a
  download is finished (confirmed by Erik), so partial files aren't a concern.
- **The path contains a space** (`Extreme SSD`). Every command and config must
  handle it.
- **Run order.** `brendan`'s run should not be delayed or affected by `mouse`.
- **Deployment.** Production runs from this checkout's `.venv`, so merged code goes
  live on the next nightly run.

## Acceptance conditions

- A nightly run with no new files in the folder reads no file contents, apart from
  files whose size or modified time changed.
- A new completed torrent file appears in the inbox under `mouse/` after the next
  nightly run, is processed by the batch pipeline, and is recorded with source
  `mouse`.
- Files from the one-time load that are already in the folder are recognized as
  owned or rejected and are not re-imported. The first run may hash them all once.
- An unmounted or missing source folder, an empty leftover mount point, or a
  different drive at the same path each produce a failure email that names the
  reason, and nothing is imported. Other sources are unaffected.
- No examined or admitted file passes through `imports/cache`. Each examined file
  is read once to hash it, and each admitted file is read once more to copy it.
- `brendan` and `mouse` receipts, emails and `library-stats.md` rows use the shared
  vocabulary, and earlier `brendan` history still reads correctly.
- Deleting or renaming files in the folder changes nothing in the library.

## Out of scope

- Uploading Brendan-bound `mouse` content to Brendan's OneDrive automatically.
  That's a later step and depends on setting up a OneDrive token with write access.
  Until then Erik runs `export --source mouse --type games` and uploads by hand.
- Any torrent or RSS handling, and qBittorrent integration.
- A fixed mount for the drive (fstab or systemd by UUID). Desirable, but deferred.

## Settled decisions

- Source name: `mouse`.
- Cost model: a full nightly metadata walk is fine. Hashing is limited to new or
  changed files (option (a), confirmed 2026-12-12).
- Admitted files are copied, not moved. The source folder is never modified.
- Behavior once files are in the inbox is identical to the `brendan` source.
- From the workshop on 2026-12-12:
  - **Hash in place, copy once.** A local provider proves content by hashing files
    where they sit, recording them as source proofs (see behavior item 2 for why
    not the library digest cache), and publishes directly
    from the source folder. This deliberately adds one narrow, optional provider
    capability to the engine instead of reusing the OneDrive download-and-stage
    path. It accepts a small risk of the two paths drifting in exchange for avoiding
    a full extra write and read of every examined file.
  - **Pin the source to its drive's filesystem UUID**, recorded at registration.
    This replaces a plain "is it mounted" check and writes no marker file to the
    drive.
  - **One reporting vocabulary for every source.** Brendan's reporting changes too,
    with old receipts mapped so history stays readable.

## Implementation notes (inspected, not yet designed)

- Sources are pluggable through the `Provider` protocol in
  [sync/providers.py](../../apps/rpg-librarian/src/rpg_librarian/sync/providers.py):
  `observe`, `validate`, `download`, `close`. Today only `onedrive` is registered in
  `PROVIDERS`. For a local folder, "download" is a copy.
- The sync engine in
  [sync/ingestion.py](../../apps/rpg-librarian/src/rpg_librarian/sync/ingestion.py)
  already stores proven hashes per remote version (`sync_content`), reuses ownership
  bindings, and only hashes an unmatched file when a local file or rejected record
  has the same size. A local provider should reuse this rather than duplicate it.
- The registry (`sync-source add`) and the `--provider` CLI choice currently accept
  only `onedrive`.
- Today `Ingestion.download` writes each examined or admitted file into
  `imports/cache` (up to `--max-cache-bytes`), re-hashes it there, and publishes
  from that cache. The local path has to bypass all three steps.
  (`Ownership.digest` in
  [sync/ownership.py](../../apps/rpg-librarian/src/rpg_librarian/sync/ownership.py)
  was the cache first considered. It wasn't used, for the reason given in behavior
  item 2.)
- The report columns live in `COLUMNS` in
  [services/library_stats.py](../../apps/rpg-librarian/src/rpg_librarian/services/library_stats.py)
  and read receipt fields such as `downloaded_files`, `downloaded_bytes`,
  `request_attempts` and `retry_events`.

## Quality rubric

Approved by Erik on 2026-12-12.

**What is judged:** the `mouse` local-folder source and its place in the nightly sync.
The intended effect is that new torrent content reaches the library every night,
cheaply and safely, the same way `brendan` content does. Judgments are qualitative and
explained in words, one dimension at a time.

- **Incremental efficiency.** The nightly cost depends on what is new, not on how big
  the folder is. File contents are read and hashed only when a file is new or changed,
  and the run stays light as the torrent folder grows.
- **Fails loudly.** When the source isn't really there or doesn't look right (an
  unmounted drive, a missing folder, or one that is empty when it shouldn't be), the
  run stops and tells Erik. It never quietly imports nothing or misreads the situation.
- **Same as Brendan.** Once found, `mouse` content follows exactly the same rules and
  pipeline as Brendan's: ownership and rejection checks, limits, receipts and filing.
  Ideally it reuses the existing sync engine rather than a second implementation that
  could drift.
- **Leaves things alone.** The source folder is never changed, so qBittorrent keeps
  seeding undisturbed. A `mouse` problem never delays or breaks `brendan`'s run.
- **Easy to see what happened.** After a run, receipts, stats and emails make it easy
  to tell what was looked at, hashed, admitted and skipped, and why.

Distinctness: a run can be efficient but silent about a missing drive, can follow
Brendan's rules but disturb the source folder, or can be safe and consistent but hard
to follow afterwards. "Easy to see what happened" is kept separate from "Same as
Brendan" because the existing receipts were designed around OneDrive. A local source
could follow all the same rules and still report confusingly, for example by showing
"downloaded" counts for what were really local copies.
