"""`intake`: manage the names that identify where files came from.

A declared intake name works like a sync source's name: files that scan finds below
`inbox/<name>/` are recorded with that source. It is for content brought in by hand,
such as a one-time bulk load, that should be exportable as a group later.

`backfill` marks existing `manual` files that a registered source's sync journal binds
to its remote content, so content that arrived before sources were recorded is
attributed too. It never changes a file that already has another source.
"""

from __future__ import annotations

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

from sqlalchemy import update
from sqlmodel import col, func, select

from ..db import session_scope
from ..errors import UsageError
from ..intake import MANUAL
from ..model import File, Root, RootKind
from ..observability import log_call_fields
from ..sync.registry import Registry, valid_name

_BATCH = 500


def run(args: argparse.Namespace, catalog_path: Path) -> int:
    registry = Registry(catalog_path)
    intakes: list[str] = registry.data.setdefault("intakes", [])
    if args.action == "list":
        return _list(registry, catalog_path)
    if args.action == "backfill":
        return _backfill(registry, catalog_path, dry_run=args.dry_run)
    if args.name is None:
        raise UsageError(f"intake {args.action} needs a name.")
    name = valid_name(args.name)
    if args.action == "add":
        if name == MANUAL:
            raise UsageError(f"{MANUAL!r} is reserved for files with no named intake.")
        if name in intakes:
            print(f"{name} is already a declared intake.")
        else:
            intakes.append(name)
            intakes.sort()
            registry.save()
            print(f"Declared intake {name}: files scanned below inbox/{name}/ get it.")
        if marked := _mark_waiting(name, catalog_path):
            print(f"Marked {marked} manual files already below inbox/{name}/.")
        return 0
    if name not in intakes:
        raise UsageError(f"{name} is not a declared intake.")
    intakes.remove(name)
    registry.save()
    print(f"Removed intake {name}; files already recorded with it keep it.")
    return 0


def _mark_waiting(name: str, catalog_path: Path) -> int:
    """Give the name to files scanned before it was declared and still in the inbox."""
    with session_scope(catalog_path) as session:
        files = session.exec(
            select(File)
            .join(Root, col(Root.id) == col(File.root_id))
            .where(col(Root.kind) == RootKind.staging)
            .where(col(File.source) == MANUAL)
            .where(func.lower(col(File.relative_path)).startswith(f"{name.lower()}/"))
        ).all()
        for file in files:
            file.source = name
            session.add(file)
        return len(files)


def _list(registry: Registry, catalog_path: Path) -> int:
    with session_scope(catalog_path) as session:
        counts = dict(
            session.exec(
                select(File.source, func.count()).group_by(col(File.source))
            ).all()
        )
    sources = set(registry.data["sources"])
    intakes = set(registry.data.get("intakes", []))
    for name in sorted(sources | intakes | set(counts)):
        kind = (
            "sync source"
            if name in sources
            else "declared intake"
            if name in intakes
            else "no named intake"
            if name == MANUAL
            else "not registered"
        )
        print(f"{name:<24} {kind:<16} {counts.get(name, 0):>9} files")
    return 0


def _backfill(registry: Registry, catalog_path: Path, *, dry_run: bool) -> int:
    marked: dict[str, int] = {}
    # Always migrate: a dry run still needs the `source` column to count against.
    with session_scope(catalog_path) as session:
        for name in sorted(registry.data["sources"]):
            journal = registry.directory / f"{name}.sqlite3"
            if not journal.is_file():
                continue
            with closing(
                sqlite3.connect(f"{journal.resolve().as_uri()}?mode=ro", uri=True)
            ) as db:
                has_table = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='sync_ownership'"
                ).fetchone()
                ids = (
                    sorted(
                        {
                            row[0]
                            for row in db.execute(
                                "SELECT file_id FROM sync_ownership "
                                "WHERE file_id IS NOT NULL"
                            )
                        }
                    )
                    if has_table
                    else []
                )
            count = 0
            for start in range(0, len(ids), _BATCH):
                chunk = ids[start : start + _BATCH]
                where = (col(File.id).in_(chunk), col(File.source) == MANUAL)
                if dry_run:
                    count += session.exec(
                        select(func.count()).select_from(File).where(*where)
                    ).one()
                else:
                    result = session.exec(  # type: ignore[call-overload]
                        update(File).where(*where).values(source=name)
                    )
                    count += result.rowcount
            marked[name] = count
            print(
                f"{name}: {'would mark' if dry_run else 'marked'} {count} files "
                f"({len(ids)} bound in its sync journal)"
            )
    log_call_fields(dry_run=dry_run, **{f"marked_{k}": v for k, v in marked.items()})
    return 0
