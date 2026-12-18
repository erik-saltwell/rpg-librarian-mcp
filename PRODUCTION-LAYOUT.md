# Production layout and usage

This document describes Erik's personal RPG Librarian deployment, confirmed through
an interview and read-only inspection on 2026-12-11. It provides context for future
feature and upgrade discussions. User workflows below describe actual usage;
implementation details describe the checkout and configuration inspected on that date.

## Purpose and ownership

Erik is the sole user and operator of this catalog. RPG Librarian maintains his own
organization of a broad digital RPG collection: rulebooks and adventures, plus
standalone maps, art, sound effects, music, and other assets. He finds content both
by asking Claude from `~/data/rpg-librarian` through MCP and by browsing or searching
the file share directly. Physical folder organization is therefore a user-facing
part of the system.

Brendan, a friend, runs a separate online archive shared by several contributors.
That archive is for games: rulebooks and adventures, principally PDFs. Maps that
belong to adventures fit its scope; standalone maps, art, and sound effects do not.
This is the shared archive's usage policy, not a statement that RPG Librarian's
importer enforces a PDF-only filter.

The personal library and shared archive have different scopes and organization.
Erik wants to receive other contributors' content, contribute appropriate content
himself, and retain his own broader collection and filing scheme.

## Deployment and storage

| Component | Production location or role |
|---|---|
| Application checkout | `~/proj/rpg-librarian-mcp` |
| CLI executable | `~/.local/bin/rpg-librarian`, resolving to the checkout's `.venv/bin/rpg-librarian` |
| Production working directory | `~/data/rpg-librarian` |
| Active SQLite catalog | `~/data/rpg-librarian/catalog.db` |
| Incoming staging root | `/phinneas/rpg/inbox` (catalog root 2, label `inbox`) |
| Organized library root | `/phinneas/rpg/library` (catalog root 1) |
| Network storage | `//phinneas/rpg`, mounted at `/phinneas/rpg` through CIFS/SMB and systemd automount |
| Source identity | `brendan`, using OneDrive |
| Scheduler | User systemd units `rpg-librarian-sync.timer` and `rpg-librarian-sync.service` |

The live catalog is local; the content roots are on the network share. The source
checkout and production state directory are separate, but the production executable
uses the checkout's environment. Changes to that checkout or environment can
therefore affect production without a separate packaged deployment step.

The working directory also contains:

- `imports/`: source journals such as `brendan.sqlite3`, a local hash cache, and
  historical import artifacts. Current code also maintains its source registry and
  private download cache here.
- `logs/`: event logs and per-run `sync-sources/` and `process-batch/` receipts,
  stage outputs, and diagnostics.
- `backups/`: historical local catalog snapshots and operational artifacts.
- `library-stats.md`: a generated library and sync activity report.
- `.claude/skills/`, `.codex/skills/`, and `.gemini/skills/`: local copies of the
  processing and review workflows. Claude is the client Erik normally uses.
- Shell wrappers for manual batch processing and source sync.

The generated report dated 2026-12-11 counts 314,466 library files across 13 product
types. This is a scale reference, not a live count or the total number of catalog rows.

## How content enters the library

### Content shared with Brendan

1. Erik manually uploads eligible content to the place where it is processed into
   Brendan's archive. This contribution step happens outside RPG Librarian.
2. He generally waits for the nightly import rather than independently filing the
   same content locally. An incidental original may remain in Downloads or elsewhere.
3. The nightly job discovers content on Brendan's OneDrive source, excludes content
   already owned or previously rejected, and publishes admitted files into the inbox
   under the source's subfolder.
4. RPG Librarian processes the inbox and files the content using Erik's organization.

This round trip is deliberate: Brendan receives the material Erik wants to share,
while Erik receives that material and other contributors' additions through one
ingestion route. The local library does not need to mirror Brendan's folder scheme.

### Content kept outside the shared archive

Erik puts standalone assets and other content he is not sharing with Brendan directly
into `/phinneas/rpg/inbox`, then runs the batch process. The local
`process-batch.zsh` wrapper binds the command to the production catalog and inbox:

```sh
~/data/rpg-librarian/process-batch.zsh
```

Both routes use the same catalog and processing pipeline. Originals left in Downloads
are outside the two registered roots; they are not automatically part of this catalog.

## Nightly automation

The installed user timer runs at **03:00 America/Los_Angeles**, following Pacific
daylight saving changes. `Persistent=true` permits a missed activation to run when
the timer becomes active again. The service runs from `~/data/rpg-librarian`:

```sh
~/.local/bin/rpg-librarian sync-sources \
  --catalog ~/data/rpg-librarian/catalog.db \
  --inbox /phinneas/rpg/inbox
```

There is no `--source` restriction in the service: it processes all enabled registered
sources serially, in name order. Recent production receipts show the `brendan`
source.

Sources can be OneDrive folders or local folders. A local-folder source named `mouse`
is planned, for the qbittorrent-nox `complete` folder at
`/media/eriksalt/Extreme SSD/torrents/complete` (exFAT, filesystem UUID
`6E1D-D2F6`). The code supports it, but as of 2026-12-12 it is not registered.
Registering it with `sync-source add mouse --provider local --path ...` adds it to
the nightly run after `brendan`. A local source is pinned to its drive's UUID and
fails with an email whenever that drive isn't mounted at 03:00. See the application
README, "Local folder sources".

Before starting, the service resolves the automount, checks that the inbox is on a
CIFS filesystem, and checks that it is writable. It uses a private file creation
mask, logs stdout and stderr to the journal, stops a run that exceeds 12 hours, and
does not automatically restart on failure; a failed or timed-out run waits for the
next nightly activation, which Erik accepts. Source-level discovery and transfer budgets
are separate from the service timeout.

The current synchronization code:

- Maintains remote discovery cursors, source/version history, exact content proofs,
  and local ownership bindings so it can resume and avoid repeating work.
- Matches content using SHA-256 and size, with cached proofs and local verification;
  names and remote folder positions do not determine ownership. It can download
  content merely to establish a hash, without admitting it as new content.
- Reuses ownership proofs on ordinary runs and starts a full ownership reconciliation
  at least every seven days when runs occur.
- Treats remote content changes as versions to evaluate for ingestion. It does not
  directly overwrite a prior local copy or automatically declare it superseded.
- Does not propagate remote deletions into local file deletions or impose remote
  renames and organization on already filed local content.
- Recognizes recorded rejected content, including qualifying trash records and
  cleared discarded/superseded content, to avoid importing the same bytes again.
- Uses defaults of 100 new files per source, a two-hour discovery/copy budget per
  source, and a 20 GiB private staging cache per source. More than 100 pending files
  requires manual import and notification rather than automatic publication.
- Coordinates sync and batch processing through a catalog orchestration lock and
  persists unfinished admitted work for recovery.

These are the current behaviors Erik is happy with; no change to sync semantics was
requested during this interview. Source implementation:
[runner](apps/rpg-librarian/src/rpg_librarian/sync/runner.py),
[ingestion](apps/rpg-librarian/src/rpg_librarian/sync/ingestion.py),
[ownership](apps/rpg-librarian/src/rpg_librarian/sync/ownership.py), and
[OneDrive provider](apps/rpg-librarian/src/rpg_librarian/sync/providers.py).

## Processing and human review

The batch pipeline runs `quick-dedupe`, `scan`, `find-packs`, `enrich`, agent filing,
and `reorganize`, in that order. The filing agent receives an MCP configuration
explicitly bound to the production catalog. Recent generated configurations launch
the checkout's Python with `-m rpg_librarian serve --catalog` and the production
catalog path. The pipeline requires the Claude CLI to be installed and signed in.

Catalog decisions and physical placement are separate operations. Agent filing
records product type, product line, product, disposition, and uncertain cases;
`reorganize` applies physical placement. Packs let a collective asset release be
filed as one catalog entry rather than treating every member as an independent
product. This matters to the broader personal collection even though the shared
archive focuses on game documents.

Erik regularly acts on the emailed review backlog using Claude. The local
`review-items` workflow covers unresolved filing flags, blocked moves, pack discovery
issues, and deferred organization findings. It presents specific resolutions for
his choice. The `review-organization` workflow is also installed for catalog audits;
its availability does not establish how often Erik uses it. Interactive review
records decisions; physical placement remains a later reorganization step.

See the [batch runner](apps/rpg-librarian/src/rpg_librarian/batch/runner.py) and
[application documentation](apps/rpg-librarian/README.md) for implementation detail.

## Operational evidence and recovery

Per-run summaries and stage logs under the production working directory provide
the record of what actually ran. The 2026-12-11 run completed ingestion and placement
of one new file, reported one remaining review item, and recorded a sent summary
email. That is an observed run, not an assurance about future runs.

Current sync code attempts a consistent catalog backup after a run adds files to
the library. It snapshots SQLite locally before copying to
`/phinneas/rpg/library/.backups/catalog.db`, replacing the prior snapshot only when
the copy completes. This is separate from the historical local `backups/` directory.
The share's own backup policy and a complete recovery procedure for credentials,
source journals, and catalog state were not established in this interview. See the
[backup implementation](apps/rpg-librarian/src/rpg_librarian/services/catalog_backup.py).

The installed systemd service calls the CLI directly. The working directory keeps
three manual wrappers, pruned on 2026-12-11: `process-batch.zsh` (private intake),
`sync-sources.zsh` (an on-demand run of the nightly sync for all sources), and
`process-brendan.zsh` (the same sync limited to the `brendan` source).

## Context for future upgrades

Future feature discussions should account for these established usage needs:

- One personal catalog receives both shared game documents and private asset intake.
- Contribution to Brendan's archive is a manual upstream step outside RPG Librarian;
  the nightly return path is intentional.
- The shared archive's scope is narrower than the personal library's scope.
- Local organization remains independent and useful through ordinary file-share
  browsing as well as MCP queries.
- Both unattended Claude filing and interactive Claude review are used in practice.
- Network content storage, local SQLite state, and the production checkout are
  distinct parts of the deployment.

This document records the existing deployment and usage. It does not select future
features or authorize changes to production processing.
