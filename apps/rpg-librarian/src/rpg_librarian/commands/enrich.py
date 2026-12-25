"""`enrich`: gather candidate evidence for files already in the catalog.

Every source writes one row per entry (a file, or a pack: one lookup for all its
members, from its folder names and its members' pooled text): the query used, the
results, and when they were fetched. A query that finds nothing still writes a row, so
the entry is not asked again. A failure writes an `error` row and no evidence row, so
it is retried on the next run. A source that becomes unusable (bad key, exhausted
quota) stops for the rest of the run instead of failing every remaining entry.

`--repair` redoes rows whose saved search named the intake a file came from instead of
the file (`enrichment.repair`). It only lists them unless `--apply` is given. A row is
replaced once its new search succeeds, so a stopped run resumes where it left off.

Evidence is candidate signal for the LLM session, never an asserted identification.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath

from sqlalchemy import exists, func
from sqlmodel import Session, col, select

from rpg_librarian_tools.files import MediaType

from ..db import session_scope
from ..enrichment.base import FatalSourceError, SearchSource, Source
from ..enrichment.parallel import Job, run_jobs, split
from ..enrichment.queries import FileContext, PackFacts, product_folders
from ..enrichment.registry import SOURCES
from ..enrichment.repair import is_trashed, names_intake
from ..entries import keyed_by_entry
from ..error_rows import clear_error, record_error
from ..errors import UsageError
from ..infrastructure.job_lock import catalog_job_lock
from ..model import (
    Disposition,
    Entry,
    EvidenceFields,
    File,
    FileMetadata,
    FileText,
    FileTextAnalysis,
    Pack,
    Root,
    RootKind,
)
from ..model.core import EntryMetadataBase, FileMetadataBase
from ..observability import FileTracker, log_call_fields
from ..progress import report, track
from ..services.pack_info import pack_views

# A pack's pooled text: its members' samples, documents first, up to this many chars.
POOLED_TEXT_CHARS = 12_000
# One catalog query answering for this many products is not about any of them: the sign
# of a junk title, or of a query built from the wrong folder.
REPEATED_QUERY_PRODUCTS = 10
_SHOWN_REPEATED = 10
_SHOWN_REPAIRS = 10  # examples per source in a repair preview
# SQLite caps bound parameters per query at 32,766; chunk `IN (...)` safely below it.
_SQL_IN_CHUNK = 10_000


def _chunks(values: Sequence[int], size: int = _SQL_IN_CHUNK) -> list[Sequence[int]]:
    return [values[i : i + size] for i in range(0, len(values), size)]


@dataclass
class SourceStats:
    eligible: int = 0
    removed: int = 0  # stale rows dropped by --force
    attempted: int = 0
    with_results: int = 0
    empty: int = 0
    errors: int = 0
    queries: int | None = None  # distinct requests, when entries share them
    skipped_reason: str | None = None
    stopped_reason: str | None = None
    # Queries used by this run that answer for too many products -> how many.
    repeated_queries: dict[str, int] = field(default_factory=dict)


def _eligible(
    session: Session, source: Source, force: bool, entry_ids: list[int] | None = None
) -> list[FileContext]:
    """Files a source has not yet covered, as contexts, in catalog order."""
    all_roots = session.exec(select(Root)).all()
    roots = {r.id: r.path for r in all_roots}
    libraries = {r.id for r in all_roots if r.kind is RootKind.library}
    statement = (
        select(File, Entry, FileMetadata, FileText)
        .join(Entry, col(Entry.file_id) == col(File.id))
        .join(FileMetadata, col(FileMetadata.file_id) == col(File.id), isouter=True)
        .join(FileText, col(FileText.file_id) == col(File.id), isouter=True)
        .where(col(File.missing_since).is_(None))
        .where(col(File.disposition) != Disposition.duplicate)
        .order_by(col(File.id))
    )
    if not force:
        table = source.table
        if issubclass(table, EntryMetadataBase):
            covered = col(table.entry_id) == col(Entry.id)
        else:
            covered = col(table.file_id) == col(File.id)
        statement = statement.where(~exists().where(covered))

    contexts = []
    if entry_ids is None:
        rows = session.exec(statement).all()
    else:
        rows = []
        for chunk in _chunks(entry_ids):
            rows.extend(session.exec(statement.where(col(Entry.id).in_(chunk))).all())
        rows.sort(key=lambda row: row[0].id or 0)
    for file, entry, metadata, text in rows:
        assert file.id is not None and entry.id is not None
        contexts.append(
            FileContext(
                file_id=file.id,
                entry_id=entry.id,
                path=str(Path(roots[file.root_id]) / file.relative_path),
                relative_path=file.relative_path,
                title=metadata.title if metadata else None,
                isbn=text.isbn if text else None,
                media_type=file.media_type.value if file.media_type else None,
                sample_pages=(text.sample_pages or {}) if text else None,
                library=file.root_id in libraries,
                sources=frozenset({file.source}),
            )
        )
    if issubclass(source.table, EntryMetadataBase):
        contexts += _pack_contexts(session, source, force, roots, libraries, entry_ids)
    return contexts


def _pack_contexts(
    session: Session,
    source: Source,
    force: bool,
    roots: dict[int | None, str],
    libraries: set[int | None],
    entry_ids: list[int] | None = None,
) -> list[FileContext]:
    """Packs a source has not yet covered, as contexts, in entry order."""
    table = source.table
    assert issubclass(table, EntryMetadataBase)
    statement = (
        select(Pack, Entry)
        .join(Entry, col(Entry.pack_id) == col(Pack.id))
        .order_by(col(Entry.id))
    )
    if not force:
        statement = statement.where(
            ~exists().where(col(table.entry_id) == col(Entry.id))
        )
    if entry_ids is None:
        rows = session.exec(statement).all()
    else:
        rows = []
        for chunk in _chunks(entry_ids):
            rows.extend(session.exec(statement.where(col(Entry.id).in_(chunk))).all())
        rows.sort(key=lambda row: row[1].id or 0)
    views = pack_views(session, [pack.id for pack, _ in rows if pack.id is not None])
    contexts = []
    for pack, entry in rows:
        assert pack.id is not None and entry.id is not None
        view = views[pack.id]
        if view.members == 0:
            continue  # every member is missing from the share
        members = session.exec(
            select(File, FileMetadata, FileText)
            .join(FileMetadata, col(FileMetadata.file_id) == col(File.id), isouter=True)
            .join(FileText, col(FileText.file_id) == col(File.id), isouter=True)
            .where(col(File.pack_id) == pack.id)
            .where(col(File.missing_since).is_(None))
            .order_by(col(File.relative_path))
        ).all()
        library = view.root_id in libraries
        sources = frozenset(file.source for file, _, _ in members)
        folders = product_folders(view.folder, library=library, sources=sources)
        titles = tuple(
            metadata.title
            for file, metadata, _ in members
            if metadata is not None
            and metadata.title
            and file.media_type is not None
            and file.media_type.value == "pdf"
            and not file.relative_path.lower().endswith(".ai")
        )
        root_path = roots[view.root_id]
        contexts.append(
            FileContext(
                file_id=None,
                entry_id=entry.id,
                path=str(Path(root_path) / view.folder),
                relative_path=view.folder,
                sample_pages=_pooled_text(view.folder, members),
                pack=PackFacts(
                    root_folder=folders[-1] if folders else "",
                    parent_folder=folders[-2] if len(folders) > 1 else "",
                    member_titles=titles,
                ),
                library=library,
                sources=sources,
            )
        )
    return contexts


def _pooled_text(
    folder: str, members: Sequence[tuple[File, FileMetadata | None, FileText | None]]
) -> dict[str, str] | None:
    """Members' text samples, documents first, keyed "<path in pack>#<page>", capped at
    `POOLED_TEXT_CHARS`. None when no member has a sample."""
    sampled = [(file, text) for file, _, text in members if text is not None]
    if not sampled:
        return None
    sampled.sort(
        key=lambda pair: (
            pair[0].media_type is None
            or pair[0].media_type.value not in ("pdf", "text"),
            pair[0].relative_path,
        )
    )
    pooled: dict[str, str] = {}
    room = POOLED_TEXT_CHARS
    for file, text in sampled:
        path = PurePosixPath(file.relative_path)
        name = str(path.relative_to(folder)) if folder else str(path)
        for page, content in (text.sample_pages or {}).items():
            if room <= 0:
                return pooled
            pooled[f"{name}#{page}"] = content[:room]
            room -= len(pooled[f"{name}#{page}"])
    return pooled


@dataclass
class Repairs:
    """The rows of one source that `--repair` redoes, and what was left alone."""

    contexts: list[FileContext]
    saved: dict[int, str]  # entry id -> the bad query
    unwanted: int  # bad rows for entries this source no longer looks up
    other_outdated: int  # rows with a query today's code would not send, out of scope


def _repairs(
    session: Session, source: SearchSource, entry_ids: list[int] | None = None
) -> Repairs:
    table = source.table
    assert issubclass(table, EntryMetadataBase) and issubclass(table, EvidenceFields)
    rows = session.exec(select(col(table.entry_id), col(table.query))).all()
    queries = {entry_id: query for entry_id, query in rows}
    found = Repairs([], {}, 0, 0)
    for context in _eligible(session, source, True, entry_ids):
        saved = queries.get(context.entry_id)
        if saved is None:
            continue
        current = source.queries(context)
        if names_intake(saved, context, current):
            if source.wants(context):
                found.contexts.append(context)
                found.saved[context.entry_id] = saved
            else:
                found.unwanted += 1
        elif saved and saved not in current and not is_trashed(context):
            found.other_outdated += 1
    return found


def _has_results(row: EntryMetadataBase | FileMetadataBase) -> bool:
    if isinstance(row, EvidenceFields):
        return bool(row.results)
    if isinstance(row, FileTextAnalysis):
        return bool(row.description or row.possible_system)
    return True


def _repeated_queries(
    session: Session, source: Source, used: set[str]
) -> dict[str, int]:
    """Which of these queries answer for `REPEATED_QUERY_PRODUCTS` or more products,
    most first. Counts the whole table, so a slow leak over many runs shows too. An
    unfiled PDF counts as a product of its own. Only sources that look each PDF up by
    name are checked: media files share a pack's Google query on purpose."""
    table = source.table
    if not used or not (
        issubclass(table, EntryMetadataBase) and issubclass(table, EvidenceFields)
    ):
        return {}
    products = func.count(
        func.distinct(func.coalesce(col(Entry.product_id), -col(Entry.id)))
    )
    rows = session.exec(
        select(col(table.query), products)
        .join(Entry, col(Entry.id) == col(table.entry_id))
        .join(File, col(File.id) == col(Entry.file_id))
        .where(col(File.media_type) == MediaType.pdf)
        .where(col(table.query) != "")
        .group_by(col(table.query))
        .having(products >= REPEATED_QUERY_PRODUCTS)
        .order_by(products.desc())
    ).all()
    return {query: count for query, count in rows if query in used}


def _run_source(
    session: Session, source: Source, args: argparse.Namespace
) -> SourceStats:
    stats = SourceStats()
    reason = source.unavailable_reason()
    if reason is not None:
        stats.skipped_reason = reason
        return stats

    source.begin_run()
    report(
        f"Prepare {source.name} enrichment", detail="Finding entries without evidence"
    )
    entry_ids = getattr(args, "entry_ids", None)
    if getattr(args, "repair", False):
        assert isinstance(source, SearchSource)
        everything = _repairs(session, source, entry_ids).contexts
    else:
        everything = _eligible(session, source, args.force, entry_ids)
    context_prefix = getattr(args, "context_prefix", None)
    if context_prefix:
        everything = [
            replace(c, relative_path=c.relative_path.removeprefix(context_prefix + "/"))
            for c in everything
        ]
    contexts = [c for c in everything if source.wants(c)]
    if args.force:
        # A source's rules can change. Rows it holds for files it no longer wants
        # (evidence from an earlier, noisier rule) are stale: drop them.
        for context in everything:
            key = context.entry_id if keyed_by_entry(source.table) else context.file_id
            stale = None if source.wants(context) else session.get(source.table, key)
            if stale is not None:
                session.delete(stale)
                stats.removed += 1
        session.commit()
    stats.eligible = len(contexts)
    if args.limit is not None:
        contexts = contexts[: args.limit]
    # A source whose entries share queries (Google: one per pack folder) reports
    # progress in queries, so the bar shows the requests it will actually make.
    query_of = getattr(source, "query", None)
    queries = [query_of(c) for c in contexts] if query_of else None
    if queries is not None:
        stats.queries = len(set(queries))
    started: set[str] = set()
    used: set[str] = set()

    total = stats.queries if stats.queries is not None else len(contexts)
    with track(
        f"enrich {source.name}",
        total,
        unit="queries" if queries is not None else "entries",
    ) as progress:
        done = 0
        for index, context in enumerate(contexts, start=1):
            deadline = getattr(args, "deadline", None)
            if deadline is not None and time.monotonic() >= deadline:
                stats.stopped_reason = "run deadline"
                break
            progress(done, context.relative_path, stats.errors)
            stats.attempted += 1
            try:
                with FileTracker(
                    context.file_id, Path(context.path), source=source.name
                ):
                    row = source.fetch(context)
            except FatalSourceError as error:
                record_error(session, context.entry_id, source.stage, error)
                session.commit()
                stats.stopped_reason = str(error)
                break
            except Exception as error:
                record_error(session, context.entry_id, source.stage, error)
                stats.errors += 1
            else:
                if row is not None:
                    if isinstance(row, EntryMetadataBase):
                        row.entry_id = context.entry_id
                    else:
                        assert context.file_id is not None  # packs have no file rows
                        row.file_id = context.file_id
                    session.merge(row)
                    if isinstance(row, EvidenceFields):
                        used.add(row.query)
                    clear_error(session, context.entry_id, source.stage)
                    if _has_results(row):
                        stats.with_results += 1
                    else:
                        stats.empty += 1
            session.commit()  # one file, one transaction
            if queries is not None:
                started.add(queries[index - 1])
            done = len(started) if queries is not None else index
            progress(done, context.relative_path, stats.errors)
    stats.repeated_queries = _repeated_queries(session, source, used)
    return stats


def run(args: argparse.Namespace, catalog_path: Path) -> int:
    """Run the chosen sources (default: all) over files lacking their evidence."""
    names = args.source or list(SOURCES)
    if args.limit is not None and args.limit < 1:
        raise UsageError("--limit must be at least 1.")
    # Callers inside the application build their own arguments, without these flags.
    repair, apply = getattr(args, "repair", False), getattr(args, "apply", False)
    parallel = getattr(args, "parallel", True)
    if apply and not repair:
        raise UsageError("--apply only goes with --repair.")
    if not repair:
        if parallel:
            return _run_in_parallel(args, catalog_path, names, repair=False)
        return _run_sources(args, catalog_path, names)

    if args.force:
        raise UsageError("--repair and --force cannot be combined.")
    searches = [n for n, s in SOURCES.items() if isinstance(s, SearchSource)]
    if wrong := [name for name in args.source or [] if name not in searches]:
        raise UsageError(f"--repair does not cover {', '.join(wrong)}.")
    names = args.source or searches
    if not apply:
        return _preview_repairs(args, catalog_path, names)
    with catalog_job_lock(catalog_path):  # a nightly sync must not run alongside
        if parallel:
            return _run_in_parallel(args, catalog_path, names, repair=True)
        return _run_sources(args, catalog_path, names)


def _run_in_parallel(
    args: argparse.Namespace,
    catalog_path: Path,
    names: Sequence[str],
    *,
    repair: bool,
) -> int:
    """Run the chosen sources concurrently, splitting slow sources across workers."""
    results: dict[str, SourceStats] = {}
    jobs: list[Job] = []
    entry_ids_filter = getattr(args, "entry_ids", None)
    context_prefix = getattr(args, "context_prefix", None)
    deadline = getattr(args, "deadline", None)
    with session_scope(catalog_path) as session:
        for name, source in SOURCES.items():
            if name not in names:
                continue
            if repair and not isinstance(source, SearchSource):
                continue
            if reason := source.unavailable_reason():
                results[name] = SourceStats(skipped_reason=reason)
                continue
            removed = 0
            if repair:
                assert isinstance(source, SearchSource)
                contexts = _repairs(session, source, entry_ids_filter).contexts
            else:
                everything = _eligible(session, source, args.force, entry_ids_filter)
                if context_prefix:
                    everything = [
                        replace(
                            c,
                            relative_path=c.relative_path.removeprefix(
                                context_prefix + "/"
                            ),
                        )
                        for c in everything
                    ]
                contexts = [c for c in everything if source.wants(c)]
                if args.force:
                    for context in everything:
                        if source.wants(context):
                            continue
                        key = (
                            context.entry_id
                            if keyed_by_entry(source.table)
                            else context.file_id
                        )
                        stale = session.get(source.table, key)
                        if stale is not None:
                            session.delete(stale)
                            removed += 1
                    session.commit()
            results[name] = SourceStats(eligible=len(contexts), removed=removed)
            chosen = contexts[: args.limit]
            deadline_seconds = (
                max(0.0, deadline - time.monotonic()) if deadline is not None else None
            )
            jobs += split(
                name,
                [c.entry_id for c in chosen],
                repair=repair,
                force=args.force,
                context_prefix=context_prefix,
                deadline_seconds=deadline_seconds,
            )

    if not jobs:
        _report_sources(results)
        return 0
    if len(jobs) == 1:
        _add_stats(results[jobs[0].source], _enrich_job(jobs[0], catalog_path))
        _report_sources(results)
        return 0

    failed = False
    outcomes = run_jobs(jobs, catalog_path, _enrich_job)
    for job, outcome in zip(jobs, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            failed = True
            print(f"error: {job.label} failed: {outcome!r}", file=sys.stderr)
        else:
            _add_stats(results[job.source], outcome)
    _report_sources(results)
    return 1 if failed else 0


def _enrich_job(job: Job, catalog_path: Path) -> SourceStats:
    """One process's share of a parallel enrichment run."""
    deadline = (
        time.monotonic() + job.deadline_seconds
        if job.deadline_seconds is not None
        else None
    )
    args = argparse.Namespace(
        entry_ids=job.entry_ids,
        repair=job.repair,
        force=job.force,
        limit=None,
        context_prefix=job.context_prefix,
        deadline=deadline,
    )
    # Already migrated by the parent, and processes must not migrate at once.
    with session_scope(catalog_path, migrate=False) as session:
        return _run_source(session, SOURCES[job.source], args)


def _add_stats(total: SourceStats, part: SourceStats) -> None:
    total.attempted += part.attempted
    total.with_results += part.with_results
    total.empty += part.empty
    total.errors += part.errors
    if part.queries is not None:
        total.queries = (total.queries or 0) + part.queries
    total.stopped_reason = total.stopped_reason or part.stopped_reason
    total.repeated_queries |= part.repeated_queries


def _preview_repairs(
    args: argparse.Namespace, catalog_path: Path, names: Sequence[str]
) -> int:
    """List what `--repair --apply` would redo; sends and writes nothing."""
    counts = {}
    with session_scope(catalog_path) as session:
        for name, source in SOURCES.items():
            if name not in names or not isinstance(source, SearchSource):
                continue
            found = _repairs(session, source, getattr(args, "entry_ids", None))
            counts[name] = len(found.contexts)
            print(f"{name}: {len(found.contexts)} bad rows to redo")
            if found.unwanted:
                print(f"  {found.unwanted} more are for entries it no longer looks up")
            if found.other_outdated:
                print(
                    f"  not included: {found.other_outdated} rows with another query "
                    "that would not be sent today"
                )
            step = max(1, len(found.contexts) // _SHOWN_REPAIRS)
            for context in found.contexts[::step][:_SHOWN_REPAIRS]:
                new = " | ".join(source.queries(context)) or "(nothing to search for)"
                print(f"  {found.saved[context.entry_id]!r} -> {new}")
    log_call_fields(repairs=counts)
    print("Preview only. Add --apply to redo these searches.")
    return 0


def _run_sources(
    args: argparse.Namespace, catalog_path: Path, names: Sequence[str]
) -> int:
    results: dict[str, SourceStats] = {}
    with session_scope(catalog_path) as session:
        for name in SOURCES:  # fixed run order, whatever order --source was given in
            if name in names:
                results[name] = _run_source(session, SOURCES[name], args)
    _report_sources(results)
    return 0


def _report_sources(results: dict[str, SourceStats]) -> None:
    for name, stats in results.items():
        if stats.skipped_reason:
            print(f"{name}: skipped ({stats.skipped_reason})")
            continue
        print(
            f"{name}: {stats.attempted} attempted, {stats.with_results} with results, "
            f"{stats.empty} empty, {stats.errors} errors"
            + (f", {stats.queries} queries" if stats.queries is not None else "")
            + (f", {stats.removed} stale removed" if stats.removed else "")
        )
        if stats.stopped_reason:
            print(f"  warning: {name} stopped early: {stats.stopped_reason}")
        for query, count in list(stats.repeated_queries.items())[:_SHOWN_REPEATED]:
            print(f"  warning: {name} query {query!r} is shared by {count} products")
        if (more := len(stats.repeated_queries) - _SHOWN_REPEATED) > 0:
            print(f"  warning: {name} has {more} more shared queries")
    log_call_fields(sources={n: vars(s) for n, s in results.items()})
