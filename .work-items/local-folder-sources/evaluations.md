# Adding local folders as sources: evaluations

## 2026-12-12: workshop assessment of the design

**Evaluated:** the design as recorded in [intent.md](intent.md) after the 2026-12-12
workshop. It includes hashing in place and copying once, pinning the source to its
drive's UUID, and one reporting vocabulary for every source. Nothing is built yet, so
these are judgments of the design's apparent potential, not of how it performs.

**Rubric:** the approved "Quality rubric" section of intent.md (2026-12-12).

| Dimension | Judgment and reasoning |
|---|---|
| Incremental efficiency | Very good in design. A normal night costs a metadata walk. Each examined file is read once in place, each admitted file is copied once directly to the inbox, and nothing goes through `imports/cache`. The first run has to read every file from the one-time load once, which can't be avoided. |
| Fails loudly | Strong in design. The UUID-pinned mount check catches a missing folder, a leftover empty mount point and a different drive, and the email names which. Remaining gap: the right drive with its files gone produces a quiet night, which is harmless because sync never applies deletions to the library. |
| Same as Brendan | Strong. Ownership, rejection checks, limits and the pipeline are all shared through the existing engine. Slightly lowered by the one narrow, optional provider capability for hashing in place and publishing directly, a small drift risk taken on knowingly. The shared reporting vocabulary helps slightly in the other direction. |
| Leaves things alone | Strong. Files are copied, never moved, nothing is written to the drive (no marker file), and `mouse` runs after `brendan`. |
| Easy to see what happened | Good in design. Shared counters (seen, hashed, fetched, new, published) make `brendan` and `mouse` rows comparable, with source-specific details only where they apply. Not demonstrated until the receipts and report are built. |

**How the design got here (workshop rounds):**

1. Baseline: efficiency suffered from the OneDrive-oriented staging copy, the mount
   check was only a heuristic, and the reporting vocabulary was OneDrive-specific.
2. Kept **hash in place, copy once**. Efficiency rose sharply and visibility
   improved somewhat. "Same as Brendan" dropped slightly.
3. Kept **pin the source to its drive's UUID**. "Fails loudly" became strong.
4. Kept **one reporting vocabulary for every source**. "Easy to see what happened"
   improved, and "Same as Brendan" improved slightly.

After round 4, no further substantial improvement was apparent. The remaining
questions are design details for planning.

## 2026-12-12: after implementation (branch `local-folder-sources`)

**Evaluated:** the implemented code and its tests (see [progress.md](progress.md)),
against the same rubric.

| Dimension | Judgment and reasoning |
|---|---|
| Incremental efficiency | Shown on the source side: quiet runs read no source contents, a new file is hashed once and copied once, and nothing is staged. **Not met on the library side:** confirming ownership re-hashes library copies over SMB after every CIFS remount, because the cached signature includes the device number, which changes (diagnosed in progress.md). Until that's fixed, a quiet `mouse` night can be expensive. |
| Fails loudly | Shown: a missing folder, root-filesystem, tmpfs and wrong-UUID cases are each refused with a specific message, and in a sync run they mark the source failed and send an email naming the reason. Not exercised: unplugging the real drive. |
| Same as Brendan | Strong: the matching, limits, publication and pipeline code is shared, and the staged path still passes when forced through a local provider. The in-place branch is narrow and typed (`InPlaceProvider`). |
| Leaves things alone | Shown: the source folder was unchanged after runs, and dotfiles and symlinks were skipped. `brendan` runs first by name order. |
| Easy to see what happened | Shown: the shared receipt fields and stats columns render for both a local source and Brendan's existing history, and OneDrive-only columns are hidden for local sources. |

**Update, same day:** the remount problem was fixed (`same_file` ignores the
device number; verified on production's cache and in a simulated remount). The
library side of Incremental efficiency is now addressed. That still has to be
confirmed by a production night after a remount.
