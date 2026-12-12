---
name: "Adding local folders as sources"
status: implementing
---

# Adding local folders as sources

Let `sync-sources` use a local folder as a registered source. The first is `mouse`,
the qbittorrent-nox `complete` folder on the external SSD. The nightly job processes
it after `brendan`, hashing only new or changed files, and it goes through the same
pipeline once files are in the inbox.

- [Intent](intent.md), including the approved quality rubric
- [Evaluations](evaluations.md)
- [Plan](plan.md)
- [Progress](progress.md)

Resume note (2026-12-12): implementation is finished and verified on the branch
`local-folder-sources`; see progress.md. `mouse` is deliberately not registered in
production yet. Remaining: confirm the first nightly `brendan` receipt after the
merge. When Erik is ready, do the one-time load and then register `mouse` (commands
are in progress.md).
