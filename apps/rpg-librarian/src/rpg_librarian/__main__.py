from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

from .commands import (
    add_source,
    clean,
    enrich,
    export,
    find_packs,
    imports,
    init,
    intake,
    library_stats,
    process_batch,
    quick_dedupe,
    reorganize,
    sanitize_filenames,
    scan,
    serve,
    sync_sources,
    tools,
)
from .config import load_env, resolve_catalog_path
from .enrichment.registry import SOURCES
from .errors import UsageError
from .model import ProcessingStage
from .observability import CallTracker, configure_wide_event_logs

Handler = Callable[[argparse.Namespace, Path], int]

_VERBS = {
    "sync-sources": "Download and process registered sources serially.",
    "sync-source": "Manage, authorize and inspect registered download sources.",
    "library-stats": "Rebuild library-stats.md beside the catalog.",
    "process-batch": "Run the batch pipeline unattended and report the review backlog.",
    "import-source": "Register, authorize or check the Brendan OneDrive source.",
    "import-run": "Retired: use sync-sources --source brendan.",
    "import-status": "Show import progress, unfinished folders and reviews.",
    "import-reviews": "Export unresolved importer reviews as JSON.",
    "import-review": "Resolve an importer-level review.",
    "init": "Create the catalog and register the library root.",
    "add-source": "Register a staging root (a dump folder).",
    "scan": "Walk roots and record files, hashes, and metadata.",
    "quick-dedupe": "Hash inbox files and catalog/move only exact duplicates to trash.",
    "clean": "Permanently empty library trash, remove its records, and compact SQLite.",
    "find-packs": "Identify packs (map packs, token sets, ...) with an LLM.",
    "enrich": "Look up external evidence and extract with an LLM.",
    "update-product": "Record a judgment about entries (the MCP writer).",
    "move-product": "Move a whole product to another line or type.",
    "delete-empty-products": "Delete products no entry points at.",
    "clear-errors": "Clear recorded errors (all, or only some stages).",
    "report-entry": "Everything known about one entry.",
    "report-product": "One product with its files.",
    "report-line": "One product line with its products.",
    "report-pack": "One pack with every subfolder and member file.",
    "create-pack": "Make the files below a folder one pack, by hand.",
    "add-to-pack": "Add a file, or a folder's files, to a pack.",
    "remove-from-pack": "Take a file, or a folder's files, out of a pack.",
    "list-unfiled": "The worklist: folders and files not yet filed.",
    "list-types": "Product types with counts.",
    "list-lines": "Product lines with aliases.",
    "reorganize": "Make the share match the catalog.",
    "export": "Copy filed library files to a folder, each file once per folder.",
    "clear-export-records": "Clear recorded export history for a destination folder.",
    "intake": "List, declare or backfill the names that record where files came from.",
    "sanitize-filenames": "Preview or apply library filename cleanup.",
    "serve": "Run the MCP server on stdio.",
}


def _not_implemented(args: argparse.Namespace, catalog_path: Path) -> int:
    print(
        f"{args.command}: not implemented yet (catalog: {catalog_path})",
        file=sys.stderr,
    )
    return 2


_HANDLERS: dict[str, Handler] = {
    "sync-sources": sync_sources.run,
    "sync-source": sync_sources.source,
    "library-stats": library_stats.run,
    "process-batch": process_batch.run,
    "import-source": imports.source,
    "import-run": imports.retired_run,
    "import-status": imports.status,
    "import-reviews": imports.reviews,
    "import-review": imports.resolve,
    "init": init.run,
    "add-source": add_source.run,
    "scan": scan.run,
    "quick-dedupe": quick_dedupe.run,
    "clean": clean.run,
    "find-packs": find_packs.run,
    "enrich": enrich.run,
    "update-product": tools.update_product,
    "move-product": tools.move_product,
    "delete-empty-products": tools.delete_empty_products,
    "clear-errors": tools.clear_errors,
    "report-entry": tools.report_entry,
    "report-product": tools.report_product,
    "report-line": tools.report_line,
    "report-pack": tools.report_pack,
    "create-pack": tools.create_pack,
    "add-to-pack": tools.add_to_pack,
    "remove-from-pack": tools.remove_from_pack,
    "list-unfiled": tools.list_unfiled,
    "list-types": tools.list_types,
    "list-lines": tools.list_lines,
    "reorganize": reorganize.run,
    "export": export.run,
    "clear-export-records": export.clear_records,
    "intake": intake.run,
    "sanitize-filenames": sanitize_filenames.run,
    "serve": serve.run,
}


def build_parser() -> argparse.ArgumentParser:
    # --catalog lives on each subparser, not the top-level parser: argparse lets a
    # subparser's default override a value set before the subcommand.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--catalog",
        type=Path,
        help="Catalog file (default: $RPG_LIBRARIAN_CATALOG or ./catalog.db).",
    )

    parser = argparse.ArgumentParser(
        prog="rpg-librarian",
        description="Organize RPG content on a network share.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    verbs = {
        name: subparsers.add_parser(name, help=help_text, parents=[common])
        for name, help_text in _VERBS.items()
    }
    verbs["process-batch"].add_argument(
        "--root", type=Path, required=True, help="Registered staging inbox to scan."
    )
    sync = verbs["sync-sources"]
    sync.add_argument(
        "--inbox",
        type=Path,
        required=True,
        help="Existing registered staging root; source names become subfolders.",
    )
    sync.add_argument(
        "--source",
        action="append",
        help="Named source to sync (repeatable); default: all enabled sources.",
    )
    sync.add_argument(
        "--max-new-files",
        type=int,
        default=100,
        help="Per-source manual-import threshold after hash exclusions (default: 100).",
    )
    sync.add_argument(
        "--max-seconds",
        type=int,
        default=7200,
        help="Discovery/copy budget per source; processing completes separately.",
    )
    sync.add_argument(
        "--max-cache-bytes",
        type=int,
        default=20 * 1024**3,
        help="Private staging byte limit per source (default: 20 GiB).",
    )
    sync.add_argument(
        "--full-reconcile",
        action="store_true",
        help="Force full ownership matching (automatically runs every seven days).",
    )
    registry = verbs["sync-source"]
    registry.add_argument(
        "action",
        choices=["list", "add", "enable", "disable", "auth", "doctor", "status"],
    )
    registry.add_argument("name", nargs="?")
    registry.add_argument(
        "--provider", choices=["onedrive", "local"], default="onedrive"
    )
    registry.add_argument(
        "--path", type=Path, help="Local sources: the folder to sync from."
    )
    registry.add_argument("--account", help="Reusable account profile name.")
    registry.add_argument("--drive-id")
    registry.add_argument("--folder-id")
    registry.add_argument("--client-id")
    registry.add_argument("--token-cache", type=Path)
    registry.add_argument(
        "--authority", default="https://login.microsoftonline.com/consumers"
    )
    registry.add_argument(
        "--scopes",
        default="https://graph.microsoft.com/Files.Read.All https://graph.microsoft.com/User.Read",
    )
    source = verbs["import-source"]
    source.add_argument("action", choices=["add", "auth", "doctor"])
    source.add_argument("name", choices=["brendan"])
    source.add_argument("--inbox", type=Path)
    for name in ("import-run", "import-status", "import-reviews"):
        verbs[name].add_argument("name", choices=["brendan"])
    verbs["import-reviews"].add_argument("--out", type=Path)
    review = verbs["import-review"]
    review.add_argument("action", choices=["resolve"])
    review.add_argument("subject")
    importer = verbs["import-run"]
    importer.add_argument(
        "--inbox",
        type=Path,
        help="On first run, a subdirectory of an existing staging root.",
    )
    importer.add_argument(
        "--folder", help="Select one top-level source folder (all missing descendants)."
    )
    importer.add_argument("--max-files", type=int, default=100)
    importer.add_argument("--max-bytes", type=int, default=5 * 1024**3)
    importer.add_argument("--max-seconds", type=int, default=7200)
    importer.add_argument("--max-entries", type=int, default=50)
    importer.add_argument(
        "--allow-oversized",
        action="store_true",
        help="Allow a single first transfer larger than the byte budget.",
    )
    importer.add_argument("--discover-only", action="store_true")
    importer.add_argument("--process-only", action="store_true")
    importer.add_argument(
        "--no-process",
        action="store_true",
        help="Copy only; completed folders remain ready for processing.",
    )
    importer.add_argument(
        "--no-email",
        action="store_true",
        help="Retain reviews without sending their digest yet.",
    )
    verbs["init"].add_argument(
        "--library", type=Path, required=True, help="The library root directory."
    )
    verbs["add-source"].add_argument(
        "path", type=Path, help="The staging (dump) directory to register."
    )
    verbs["add-source"].add_argument("--label", help="A display name for the root.")
    verbs["enrich"].add_argument(
        "--source",
        action="append",
        choices=list(SOURCES),
        help="Run only this source (repeatable). Default: all.",
    )
    verbs["enrich"].add_argument(
        "--limit", type=int, help="At most this many files per source."
    )
    verbs["enrich"].add_argument(
        "--force",
        action="store_true",
        help="Refetch files a source has already covered.",
    )
    verbs["enrich"].add_argument(
        "--repair",
        action="store_true",
        help="List saved searches that named a file's intake, not the file. "
        "Changes nothing without --apply.",
    )
    verbs["enrich"].add_argument(
        "--apply",
        action="store_true",
        help="With --repair: redo those searches and replace their rows.",
    )
    verbs["enrich"].add_argument(
        "--parallel",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Run every source at once (default). Use --no-parallel for sequential.",
    )
    up = verbs["update-product"]
    up.add_argument(
        "entry_ids", type=int, nargs="+", help="Ids of the entries to update."
    )
    up.add_argument(
        "--disposition", choices=["keep", "superseded", "discard", "unfiled"]
    )
    up.add_argument("--type", dest="product_type")
    up.add_argument("--line", dest="product_line")
    up.add_argument("--product")
    up.add_argument("--create-line", action="store_true")
    up.add_argument("--create-type", action="store_true")
    up.add_argument("--alias", action="append", help="An alias for the line.")
    up.add_argument("--review-flag", help="Defer with this reason instead of filing.")
    up.add_argument("--note", help="Why, when this resolves an open review flag.")
    for field in ("publisher", "year", "artists", "description"):
        up.add_argument(f"--{field}")
    mp = verbs["move-product"]
    mp.add_argument("product_id", type=int)
    mp.add_argument("--type", dest="product_type", required=True)
    mp.add_argument("--line", dest="product_line", required=True)
    mp.add_argument("--new-name", help="Rename the product as it moves.")
    mp.add_argument("--create-line", action="store_true")
    mp.add_argument("--create-type", action="store_true")
    mp.add_argument(
        "--keep-empty-line",
        action="store_true",
        help="Keep the old line even if it is left with no products.",
    )
    dp = verbs["delete-empty-products"]
    dp.add_argument("product_ids", type=int, nargs="+")
    dp.add_argument(
        "--keep-empty-lines",
        action="store_true",
        help="Keep lines left with no products.",
    )
    verbs["clear-errors"].add_argument(
        "--stage",
        action="append",
        choices=[stage.value for stage in ProcessingStage],
        help="Clear only this stage's errors (repeatable). Default: every error.",
    )
    verbs["report-entry"].add_argument("entry_id", type=int)
    verbs["report-pack"].add_argument("entry_id", type=int, help="The pack's entry id.")
    cp = verbs["create-pack"]
    cp.add_argument("folder", help="The folder, relative to its root.")
    cp.add_argument("--root-id", type=int)
    cp.add_argument(
        "--disposition", choices=["keep", "superseded", "discard", "unfiled"]
    )
    cp.add_argument("--type", dest="product_type")
    cp.add_argument("--line", dest="product_line")
    cp.add_argument("--product")
    cp.add_argument("--create-line", action="store_true")
    cp.add_argument("--create-type", action="store_true")
    cp.add_argument("--reason", help="Why these files are one pack.")
    for name in ("add-to-pack", "remove-from-pack"):
        verbs[name].add_argument("entry_id", type=int, help="The pack's entry id.")
        verbs[name].add_argument("path", help="A file or folder, relative to its root.")
        verbs[name].add_argument("--root-id", type=int)
    for name in ("report-product", "report-line"):
        verbs[name].add_argument("--id", type=int)
        verbs[name].add_argument("--type", dest="product_type")
        verbs[name].add_argument("--line", dest="product_line")
    verbs["report-product"].add_argument("--product")
    lu = verbs["list-unfiled"]
    lu.add_argument("--folder", help="A folder relative to its root.")
    lu.add_argument("--root-id", type=int)
    lu.add_argument("--recursive", action="store_true")
    lu.add_argument("--include-flagged", action="store_true")
    lu.add_argument("--limit", type=int, default=100)
    ll = verbs["list-lines"]
    ll.add_argument("--type", dest="product_type")
    ll.add_argument("--search")
    ll.add_argument("--limit", type=int, default=200)
    ro = verbs["reorganize"]
    ro.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would move, and change nothing.",
    )
    ro.add_argument(
        "--limit",
        type=int,
        help="Move at most this many files; skip the sweep of empty staging folders.",
    )
    ex = verbs["export"]
    ex.add_argument("destination", type=Path, help="The folder to copy files into.")
    ex.add_argument(
        "--source", help="Only files from this intake (e.g. a sync source)."
    )
    ex.add_argument(
        "--since",
        help="Only files first seen at or after this ISO date/time (local time).",
    )
    ex.add_argument(
        "--type",
        dest="product_type",
        help="Only this product type (top-level library folder); it is left out "
        "of the copied paths.",
    )
    ex.add_argument(
        "--all",
        action="store_true",
        help="Allow an export with neither --source nor --since.",
    )
    ex.add_argument(
        "--dry-run",
        action="store_true",
        help="List what would be copied, and change nothing.",
    )
    ce = verbs["clear-export-records"]
    ce.add_argument(
        "destination",
        type=Path,
        help="The destination folder whose export records to clear.",
    )
    ce.add_argument(
        "--dry-run",
        action="store_true",
        help="Show how many export records would be cleared, and change nothing.",
    )
    it = verbs["intake"]
    it.add_argument("action", choices=["list", "add", "remove", "backfill"])
    it.add_argument("name", nargs="?", help="The intake name (add, remove).")
    it.add_argument(
        "--dry-run",
        action="store_true",
        help="backfill: count the files that would be marked, and change nothing.",
    )
    cleanup = verbs["sanitize-filenames"]
    mode = cleanup.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="Back up and apply cleanup.")
    mode.add_argument("--dry-run", action="store_true", help="Preview (the default).")
    cleanup.add_argument("--out", type=Path, help="Write the full JSON rename preview.")
    verbs["scan"].add_argument(
        "--root", type=Path, help="Scan only this registered root (default: all)."
    )
    qd = verbs["quick-dedupe"]
    qd.add_argument(
        "--root",
        type=Path,
        required=True,
        help="The registered staging inbox to clean.",
    )
    qd.add_argument(
        "--dry-run",
        action="store_true",
        help="Hash and preview duplicates without catalog writes or moves.",
    )
    verbs["clean"].add_argument(
        "--dry-run",
        action="store_true",
        help="Preview trash cleanup without deleting or compacting.",
    )
    fp = verbs["find-packs"]
    fp.add_argument(
        "--root", type=Path, help="Only this registered root (default: all)."
    )
    fp.add_argument("--limit", type=int, help="At most this many model calls.")
    fp.add_argument(
        "--dry-run",
        action="store_true",
        help="Ask and store answers, but form no packs.",
    )
    fp.add_argument("--no-search", action="store_true", help="Make no Google searches.")
    verbs["scan"].add_argument(
        "--force",
        action="store_true",
        help="Re-extract every file, ignoring the size+mtime skip rule.",
    )
    return parser


def main() -> None:
    load_env()
    args = build_parser().parse_args()
    catalog_path = resolve_catalog_path(args.catalog)
    handler = _HANDLERS.get(args.command, _not_implemented)
    if args.command == "serve":
        # The server configures its own logs, and one call event for its whole
        # lifetime would say nothing; its tool calls are logged individually.
        try:
            sys.exit(handler(args, catalog_path))
        except UsageError as error:
            print(f"error: {error}", file=sys.stderr)
            sys.exit(1)
    if catalog_path.exists():
        configure_wide_event_logs(catalog_path)
    try:
        arguments = {k: str(v) for k, v in vars(args).items() if k != "command"}
        with CallTracker(args.command, transport="cli", arguments=arguments):
            code = handler(args, catalog_path)
    except UsageError as error:
        print(f"error: {error}", file=sys.stderr)
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
