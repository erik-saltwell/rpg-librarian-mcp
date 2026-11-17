---
name: "Recognize trashed and cleared content in source sync"
status: implementing
---

# Recognize trashed and cleared content in source sync

Stop source sync from treating remote files as new when the library already
rejected their bytes. Today the only local copies of 442 Brendan files are
catalog rows under `.trash/`; ownership verification skips `.trash`, so every
nightly run stops at `manual_required`, and each manual run republishes the 442
for quick-dedupe to trash again. After `clean`, the catalog rows disappear too,
so the content would return as genuinely new and be filed back into the library.

- [Plan](plan.md)

User authorized implementation on 2026-11-17. Production runs from this repo's
`.venv`, so changes apply to the next nightly sync.

Both phases (sync, then quick-dedupe) are implemented and verified on copies
and a throwaway library (see plan.md). Resume by
checking the first nightly receipt after 2026-11-18 03:00 PST under
`~/data/rpg-librarian/logs/sync-sources/`: Brendan should be `completed` with
`declined` ≈ 442 and `pending` 0. Then mark complete. Changes are uncommitted.
