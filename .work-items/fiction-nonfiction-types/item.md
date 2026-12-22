---
name: "Fiction and nonfiction product types"
status: complete
---

# Fiction and nonfiction product types

Added `fiction` and `nonfiction` to the app's seed product types (2026-12-22), owner
decision from a review of ~1,200 flagged non-RPG items (LitRPG ebooks, audiobooks,
comics, history and reference books).

Conventions (also in the bundled process-batch skill and the README):

- `fiction`: prose, comics, audiobooks, audio dramas. Franchise tie-ins use the
  franchise as the line, without edition (`Pathfinder`, `Shadowrun`); the series goes
  in the product name. Other fiction: line is the series, else the author. One book is
  one product; ebook formats and cover share it. No `Fiction:` prefix; non-text formats
  are marked `(Audiobook)`, `(Audio Drama)`, `(Comics)`.
- `nonfiction`: same line rule (franchise, else series or publisher series family
  such as `Osprey`, else author). Includes gaming history and art books not tied to
  one game. `Gaming History` and `Dark Osprey` move here from
  `system-agnostic-text`.
- Stay under `games`: gamebooks, mixed fiction/game material, and art books for a
  specific game.
- Discard: programming/game-development books, non-RPG magazines, trading-card
  scans, card and board games.
- Existing franchise fiction under `games` lines moves to `fiction` after owner
  approval of the candidate list.

Applied to production 2026-12-22 (backup `backups/catalog-before-20261222-fiction-types.db` and the
three process-batch skill copies in `/home/eriksalt/data/rpg-librarian/backups/`). Types
were created through `update_product` (`create_type`), not `init`, because `init`
installs skills into the library root. Filed ~930 flagged items; moved `Gaming History`
and `Dark Osprey` (their old `system-agnostic-text` products are left empty). With owner approval the same day: moved 131 franchise-fiction products (902
entries) from `games`/`system-agnostic-text` into `fiction` with the new `move-product`
command (backup `backups/catalog-before-20261222-fiction-move.db`), deleted the 22 empty
Gaming History/Dark Osprey products and their old lines, and filed the Marvel
Handbooks 3 split (96 products kept, 102 discarded). Open review flags went from 1,198
to 13 unidentified items.

Verified with `init` on a temporary catalog: both types seeded once across repeated
runs; the installed process-batch skill carries the new guidance. Ruff and
`git diff --check` passed.
