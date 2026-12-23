"""`export`: copy filed library content to a destination folder, once per file.

Only files that are kept, filed and already placed where `reorganize` puts them are
exported, so a copy always mirrors the library layout. A file filed under a type but not
yet moved (or blocked) is skipped without a record and is picked up by a later export.

A file is exported to a destination once: `export_record` remembers it whether or not
the copy is still there, so clearing the destination after uploading it is safe. The
copy keeps the library's folder hierarchy, without the type folder when `--type` is
given. Nothing in the library is changed.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from sqlmodel import col, delete, func, select

from ..db import session_scope
from ..errors import UsageError
from ..infrastructure.job_lock import catalog_job_lock
from ..model import ExportRecord, File, ProductType, Root, RootKind
from ..model.core import utc_now
from ..observability import log_call_fields
from ..progress import report
from ..services.placement import compute_placements

_CHUNK = 1024 * 1024


@dataclass
class ExportStats:
    candidates: int = 0
    exported: int = 0
    bytes_exported: int = 0
    already_exported: int = 0
    same_content: int = 0
    already_present: int = 0
    errors: int = 0
    dry_run: bool = False


@dataclass(frozen=True)
class Candidate:
    file_id: int
    library_path: str
    out_path: str
    sha256: str
    size_bytes: int


def parse_since(value: str) -> datetime:
    """An ISO date or date-time; one without a zone is local time."""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise UsageError(
            f"--since {value!r} is not an ISO date or date-time "
            "(e.g. 2026-12-11 or 2026-12-11T15:00)."
        ) from None
    return moment if moment.tzinfo is not None else moment.astimezone()


def _inside(path: Path, other: Path) -> bool:
    return path == other or other in path.parents


def run(args: argparse.Namespace, catalog_path: Path) -> int:
    if args.source is None and args.since is None and not args.all:
        raise UsageError(
            "Pass --source or --since to choose what to export, "
            "or --all to export every filed file."
        )
    since = parse_since(args.since) if args.since else None
    destination = args.destination.expanduser().resolve()
    if args.dry_run:
        return _export(args, catalog_path, destination, since)
    with catalog_job_lock(catalog_path):
        return _export(args, catalog_path, destination, since)


def clear_records(args: argparse.Namespace, catalog_path: Path) -> int:
    destination = args.destination.expanduser().resolve()
    if args.dry_run:
        return _clear_records(catalog_path, destination, dry_run=True)
    with catalog_job_lock(catalog_path):
        return _clear_records(catalog_path, destination, dry_run=False)


def _clear_records(catalog_path: Path, destination: Path, *, dry_run: bool) -> int:
    key = str(destination)
    known: list[tuple[str, int]] = []
    with session_scope(catalog_path, migrate=not dry_run) as session:
        if dry_run:
            count = session.exec(
                select(func.count())
                .select_from(ExportRecord)
                .where(col(ExportRecord.destination) == key)
            ).one()
        else:
            result = session.exec(
                delete(ExportRecord).where(col(ExportRecord.destination) == key)
            )
            count = result.rowcount or 0
        if count == 0:
            known = list(
                session.exec(
                    select(ExportRecord.destination, func.count())
                    .group_by(col(ExportRecord.destination))
                    .order_by(col(ExportRecord.destination))
                ).all()
            )
    log_call_fields(destination=key, cleared=count, dry_run=dry_run)
    noun = "record" if count == 1 else "records"
    if count == 0:
        prefix = "dry run: " if dry_run else ""
        print(f"{prefix}no export records for {destination}")
        if known:
            print("Recorded destinations:")
            for path, total in known:
                label = "record" if total == 1 else "records"
                print(f"  {path} ({total} {label})")
    elif dry_run:
        print(
            f"dry run: would clear {count} export {noun} for {destination} "
            "(files on disk are not touched)"
        )
    else:
        print(
            f"cleared {count} export {noun} for {destination} "
            "(files on disk were not touched)"
        )
    return 0


def _export(
    args: argparse.Namespace,
    catalog_path: Path,
    destination: Path,
    since: datetime | None,
) -> int:
    stats = ExportStats(dry_run=args.dry_run)
    with session_scope(catalog_path, migrate=not args.dry_run) as session:
        roots = list(session.exec(select(Root)).all())
        for root in roots:
            root_path = Path(root.path).resolve()
            if _inside(destination, root_path) or _inside(root_path, destination):
                raise UsageError(
                    f"The destination overlaps the registered root {root.path}."
                )
        library = next((r for r in roots if r.kind is RootKind.library), None)
        if library is None or not Path(library.path).is_dir():
            raise UsageError("The catalog needs a reachable library root.")
        if args.product_type is not None:
            names = set(session.exec(select(ProductType.name)).all())
            if args.product_type not in names:
                raise UsageError(
                    f"Unknown type {args.product_type!r}. "
                    f"Known types: {', '.join(sorted(names))}."
                )
        if args.source is not None:
            found = session.exec(
                select(File.id).where(col(File.source) == args.source).limit(1)
            ).first()
            if found is None:
                raise UsageError(f"No cataloged file has source {args.source!r}.")

        report("Prepare export", detail="Working out filed and placed files")
        intake = {
            file_id: (source, created_at)
            for file_id, source, created_at in session.exec(
                select(File.id, File.source, File.created_at)
            ).all()
        }
        key = str(destination)
        exported_ids = set(
            session.exec(
                select(ExportRecord.file_id).where(col(ExportRecord.destination) == key)
            ).all()
        )
        exported_content = set(
            session.exec(
                select(ExportRecord.sha256).where(col(ExportRecord.destination) == key)
            ).all()
        )

        candidates: list[Candidate] = []
        for placement in compute_placements(session):
            if (
                placement.kind != "keep"
                or not placement.settled
                or placement.sha256 is None
            ):
                continue
            parts = PurePosixPath(placement.dest).parts
            if args.product_type is not None and parts[0] != args.product_type:
                continue
            source, created_at = intake[placement.file_id]
            if args.source is not None and source != args.source:
                continue
            if since is not None and created_at < since:
                continue
            stats.candidates += 1
            if placement.file_id in exported_ids:
                stats.already_exported += 1
                continue
            if placement.sha256 in exported_content:
                stats.same_content += 1
                continue
            exported_content.add(placement.sha256)
            out = parts[1:] if args.product_type is not None else parts
            candidates.append(
                Candidate(
                    file_id=placement.file_id,
                    library_path=placement.dest,
                    out_path=str(PurePosixPath(*out)),
                    sha256=placement.sha256,
                    size_bytes=placement.size_bytes,
                )
            )

        candidates.sort(key=lambda c: c.out_path)
        library_base = Path(library.path)
        if args.dry_run:
            for c in candidates:
                source, target = library_base / c.library_path, destination / c.out_path
                print(f"EXPORT {source} -> {target}")
            stats.exported = len(candidates)
            stats.bytes_exported = sum(c.size_bytes for c in candidates)
        else:
            if candidates:
                destination.mkdir(parents=True, exist_ok=True)
            for number, c in enumerate(candidates, 1):
                report(
                    "Export",
                    completed=number - 1,
                    total=len(candidates),
                    unit="files",
                    detail=c.out_path,
                    errors=stats.errors,
                )
                outcome = _copy(
                    library_base / c.library_path, destination / c.out_path, c
                )
                if outcome is None:
                    stats.errors += 1
                    continue
                print(f"[{number}/{len(candidates)}] {c.out_path}", flush=True)
                if outcome == "present":
                    stats.already_present += 1
                else:
                    stats.exported += 1
                    stats.bytes_exported += c.size_bytes
                session.add(
                    ExportRecord(
                        file_id=c.file_id,
                        destination=key,
                        sha256=c.sha256,
                        size_bytes=c.size_bytes,
                        relative_path=c.out_path,
                        exported_at=utc_now(),
                    )
                )
                session.commit()  # each copy is recorded as soon as it is complete

    log_call_fields(**vars(stats), destination=str(destination))
    print(
        f"{'dry run: ' if stats.dry_run else ''}matching {stats.candidates}, "
        f"{'would export' if stats.dry_run else 'exported'} {stats.exported} "
        f"({stats.bytes_exported / 1024**3:.2f} GB), "
        f"already exported {stats.already_exported}, "
        f"same content already exported {stats.same_content}"
        + (
            f", already present {stats.already_present}"
            if stats.already_present
            else ""
        )
        + f", errors {stats.errors}"
    )
    return 1 if stats.errors else 0


def _copy(source: Path, target: Path, c: Candidate) -> str | None:
    """Copy and verify one file; `present` if identical content is already there."""
    if target.exists():
        if _digest(target) == c.sha256:
            return "present"
        print(f"ERROR {target}: a different file is already there; not overwritten")
        return None
    partial = target.with_name(f".{target.name}.partial")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        with source.open("rb") as reader, partial.open("wb") as writer:
            while chunk := reader.read(_CHUNK):
                digest.update(chunk)
                writer.write(chunk)
        if digest.hexdigest() != c.sha256:
            partial.unlink(missing_ok=True)
            print(
                f"ERROR {source}: its content differs from the catalog; "
                "rescan before exporting it"
            )
            return None
        stat = source.stat()
        os.replace(partial, target)
        # A timestamp the destination refuses is not worth failing for.
        with contextlib.suppress(OSError):
            os.utime(target, (stat.st_atime, stat.st_mtime))
    except OSError as error:
        partial.unlink(missing_ok=True)
        print(f"ERROR {source}: {error}")
        return None
    return "copied"


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as reader:
        while chunk := reader.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()
