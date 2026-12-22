---
name: "Fiction and nonfiction product types"
status: implementing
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

Verified with `init` on a temporary catalog: both types seeded once across repeated
runs; the installed process-batch skill carries the new guidance. Ruff and
`git diff --check` passed.
