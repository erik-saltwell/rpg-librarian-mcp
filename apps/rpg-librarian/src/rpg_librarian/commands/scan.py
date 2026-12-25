"""`scan`: make the catalog describe what is on the share.

Per root: walk every catalogable file, skip the unchanged ones (same size and
whole-second mtime as recorded), and for the rest copy the file local, hash it,
detect its media type, extract embedded and per-media metadata, sample PDF text and
barcodes or plain text, then delete the local copy. One share read serves every
extraction.

The hash join runs after each file: a match against a row whose path has gone
missing is a *move* (the row keeps its product and disposition and just changes
location); a match against a present row makes the newer copy a `duplicate`.
Rows whose path is under the library's `.trash/` are never walked and never marked
missing, but they stay in the join, so a discarded file that reappears in a later
dump is flagged as a duplicate rather than raised as a new question.

Pack members (files with `pack_id` and no entry of their own) stay in their pack when
rescanned, even with changed content: the pack's decision is about the pack. Only
their per-file rows are replaced. A member that fails a scan stage is taken out of its
pack and gets its own entry, so the error is visible and retried like any other. A
member is never demoted to a duplicate: membership stands like a filing decision.

A *new* file (not a move, not a duplicate) that arrives below a pack's root joins that
pack without any LLM call: the deepest pack whose current root (where its members are)
or original root (where it was formed) holds the file's folder. A pack whose root is a
whole root folder is never joined this way. A file someone removed from a pack is not
new, so it never rejoins.
"""

from __future__ import annotations

import argparse
import shutil
import tempfile
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import fitz
from sqlmodel import Session, col, select

from rpg_librarian_tools.files import MediaType, inspect_file
from rpg_librarian_tools.identifiers import IdentifierKind, find_publication_identifiers
from rpg_librarian_tools.pdf import extract_text, scan_identifiers

from ..db import session_scope
from ..entries import ensure_file_entry, optional_file_entry, row_key
from ..error_rows import clear_error, record_error
from ..errors import UsageError
from ..infrastructure.isolated_worker import IsolatedWorkerPool, WorkerPool
from ..infrastructure.walk import walk_files
from ..intake import known_sources, source_for, undeclared_folder
from ..membership import join, own_entry
from ..metadata.extractors import generate_extractor
from ..metadata.extractors.pdf_extractor import PdfExtractor
from ..model import (
    AudioMetadata,
    Disposition,
    DtrpgResult,
    Entry,
    Error,
    File,
    FileMetadata,
    FileText,
    FileTextAnalysis,
    GoogleSearchResult,
    ImageMetadata,
    IsbnResult,
    MeshMetadata,
    Pack,
    PdfMetadata,
    ProcessingStage,
    Root,
    RootKind,
    RpggeekResult,
    VideoMetadata,
)
from ..observability import (
    FileTracker,
    log_call_fields,
    log_file_fields,
    log_file_skipped,
    log_file_stage,
    mark_file_error,
)
from ..paths import TRASH_DIRNAME
from ..progress import activity, report, track, warning
from ..services.duplicates import duplicate_rank

# Per-file tables that `scan` owns and replaces on every (re)extraction.
_SCAN_TABLES = (
    FileMetadata,
    PdfMetadata,
    ImageMetadata,
    AudioMetadata,
    VideoMetadata,
    MeshMetadata,
    FileText,
)
# Evidence gathered by `enrich`: stale only when the file's content changed.
_EVIDENCE_TABLES = (DtrpgResult, RpggeekResult, IsbnResult, GoogleSearchResult)
_SCAN_STAGES = (ProcessingStage.scan, ProcessingStage.metadata, ProcessingStage.text)

_TEXT_SAMPLE_HEAD = 5
_TEXT_SAMPLE_TAIL = 2
_BARCODE_SAMPLE_HEAD = 2
_BARCODE_SAMPLE_TAIL = 1
# Plain text: cap both the local read and the stored UTF-8 text at 64 KiB.
# Replacement characters for invalid bytes can expand the decoded sample.
_PLAIN_TEXT_SAMPLE_BYTES = 64 * 1024


def _text_pages(page_count: int) -> tuple[int, ...]:
    head = set(range(min(_TEXT_SAMPLE_HEAD, page_count)))
    tail = set(range(max(0, page_count - _TEXT_SAMPLE_TAIL), page_count))
    return tuple(sorted(head | tail))


def _barcode_pages(page_count: int) -> tuple[int, ...]:
    head = set(range(min(_BARCODE_SAMPLE_HEAD, page_count)))
    tail = set(range(max(0, page_count - _BARCODE_SAMPLE_TAIL), page_count))
    return tuple(sorted(head | tail))


def _is_trashed(relative_path: str) -> bool:
    return PurePosixPath(relative_path).parts[:1] == (TRASH_DIRNAME,)


@dataclass
class ScanStats:
    seen: int = 0
    skipped: int = 0
    processed: int = 0
    new: int = 0
    changed: int = 0
    retry: int = 0
    moved: int = 0
    duplicates: int = 0
    missing: int = 0
    errored: int = 0
    detached: int = 0  # pack members taken out of their pack by a scan error
    joined: int = 0  # new files that joined the pack whose folder they arrived in
    unreachable_roots: list[str] = field(default_factory=list)
    # Named inbox folders that are not a declared intake -> files in them.
    undeclared_folders: dict[str, int] = field(default_factory=dict)


class Scanner:
    def __init__(
        self,
        session: Session,
        pool: WorkerPool,
        force: bool,
        known_sources: frozenset[str] = frozenset(),
    ) -> None:
        self.session = session
        self.pool = pool
        self.force = force
        # Names that identify an intake by the first inbox folder; see `intake`.
        self.known_sources = known_sources
        self.stats = ScanStats()
        # The current file's temporary copy and its real path, so error text can
        # name the file on the share instead of a throwaway local path.
        self._local_copy = ""
        self._share_path = ""
        self.library_root_id: int | None = None
        # Per root: (pack root folder, pack id), deepest first; see `_pack_for`.
        self._pack_roots: dict[int, list[tuple[str, int]]] | None = None

    # -- roots ---------------------------------------------------------------

    def collect(self, root: Root) -> list[str] | None:
        """List a root's catalogable files, or None if the root is unreachable."""
        base = Path(root.path)
        if not base.is_dir():
            self.stats.unreachable_roots.append(root.path)
            return None
        report("List scan files", detail=str(base), unit="files")
        paths = []
        for path in walk_files(base):
            relative = path.relative_to(base).as_posix()
            paths.append(relative)
            report(
                "List scan files", completed=len(paths), detail=relative, unit="files"
            )
        return paths

    def mark_missing(self, root: Root, seen_paths: set[str]) -> None:
        """Flag rows under a reachable root whose path has gone.

        Runs for every root *before* any file is processed, so that a file moved
        by hand (within a root or across roots) meets its old row already marked
        missing and is recognised as a move instead of a duplicate.
        """
        rows = self.session.exec(
            select(File)
            .where(col(File.root_id) == root.id)
            .where(col(File.missing_since).is_(None))
        ).all()
        now = datetime.now(UTC)
        for row in rows:
            if row.relative_path in seen_paths or _is_trashed(row.relative_path):
                continue
            row.missing_since = now
            self.session.add(row)
            self.stats.missing += 1
        self.session.commit()

    def process_root(
        self, root: Root, candidates: list[str], *, complete: bool = True
    ) -> None:
        base = Path(root.path)
        with (
            tempfile.TemporaryDirectory(prefix="rpg-librarian-scan-") as tmp,
            track(f"scan {root.label or base.name}", len(candidates)) as progress,
        ):
            for index, relative in enumerate(candidates, start=1):
                progress(index - 1, relative, self.stats.errored)
                self._scan_one(root, base, relative, Path(tmp))
                self.session.commit()  # one file, one transaction
                progress(index, relative, self.stats.errored)
        if complete:
            root.last_scanned_at = datetime.now(UTC)
            self.session.add(root)
            self.session.commit()

    # -- one file ------------------------------------------------------------

    def _scan_one(self, root: Root, base: Path, relative: str, local_dir: Path) -> None:
        self.stats.seen += 1
        path = base / relative
        stat = path.stat()
        size, mtime = stat.st_size, int(stat.st_mtime)

        existing = self.session.exec(
            select(File)
            .where(col(File.root_id) == root.id)
            .where(col(File.relative_path) == relative)
        ).first()

        if existing is not None and self._can_skip(existing, size, mtime):
            existing.last_seen_at = datetime.now(UTC)
            existing.missing_since = None
            self.session.add(existing)
            self.stats.skipped += 1
            log_file_skipped(existing.id, path, action="unchanged", size_bytes=size)
            return

        action = self._action(existing, size, mtime)
        if action in {"new", "changed", "retry"}:
            setattr(self.stats, action, getattr(self.stats, action) + 1)
        with FileTracker(
            existing.id if existing else None,
            path,
            root_id=root.id,
            size_bytes=size,
            action=action,
        ) as tracker:
            file = self._process(root, path, relative, size, mtime, existing, local_dir)
            tracker.file_id = file.id
            self.stats.processed += 1

    def _action(self, existing: File | None, size: int, mtime: int) -> str:
        """Why a file is being processed, for its log event."""
        if existing is None:
            return "new"
        if self.force:
            return "forced"
        if existing.size_bytes != size or existing.mtime != mtime:
            return "changed"
        return "retry"  # unchanged, but it failed last time

    def _can_skip(self, existing: File, size: int, mtime: int) -> bool:
        if self.force:
            return False
        if existing.size_bytes != size or existing.mtime != mtime:
            return False
        if existing.sha256 is None:
            return False  # never extracted successfully
        has_error = self.session.exec(
            select(Error.entry_id)
            .join(Entry, col(Entry.id) == col(Error.entry_id))
            .where(col(Entry.file_id) == existing.id)
            .where(col(Error.stage).in_(_SCAN_STAGES))
        ).first()
        return has_error is None

    def _process(
        self,
        root: Root,
        path: Path,
        relative: str,
        size: int,
        mtime: int,
        existing: File | None,
        local_dir: Path,
    ) -> File:
        now = datetime.now(UTC)
        local = local_dir / path.name
        self._local_copy, self._share_path = str(local), str(path)
        try:
            try:
                log_file_stage("copy")
                shutil.copyfile(path, local)
                log_file_stage("inspect")
                inspection = inspect_file(local)
            except Exception as error:
                file = existing or self._new_row(root, relative, size, mtime)
                file.size_bytes, file.mtime, file.last_seen_at = size, mtime, now
                file.missing_since = None
                self.session.add(file)
                self.session.flush()
                self._record_error(file, ProcessingStage.scan, error)
                self.stats.errored += 1
                return file

            log_file_fields(
                sha256=inspection.sha256, media_type=inspection.media_type.value
            )

            if existing is None:
                moved = self._find_moved(inspection.sha256)
                if moved is not None:
                    return self._apply_move(moved, root, relative, size, mtime, now)

            is_new = existing is None
            file = existing or self._new_row(root, relative, size, mtime)
            content_changed = (
                file.sha256 is not None and file.sha256 != inspection.sha256
            )
            file.size_bytes, file.mtime, file.last_seen_at = size, mtime, now
            file.missing_since = None
            file.sha256 = inspection.sha256
            file.mime_type = inspection.mime_type
            file.media_type = inspection.media_type
            self.session.add(file)
            self.session.flush()
            if file.pack_id is None:
                ensure_file_entry(self.session, file)
            if content_changed:
                self._reset_judgment(file)

            self._clear_errors(file)
            self._clear_scan_rows(file)
            self._extract(file, local, inspection.media_type)
            log_file_stage("duplicates")
            self._join_duplicates(file)
            if is_new:
                self._auto_join(file)
            return file
        finally:
            log_file_stage("cleanup")
            local.unlink(missing_ok=True)

    def note_undeclared(self, listing: Iterable[str]) -> None:
        found = (undeclared_folder(path, self.known_sources) for path in listing)
        counts = Counter(folder for folder in found if folder is not None)
        for folder in counts:
            warning(f"Inbox folder {folder} is not a declared intake")
        self.stats.undeclared_folders.update(counts)

    def _new_row(self, root: Root, relative: str, size: int, mtime: int) -> File:
        assert root.id is not None
        return File(
            root_id=root.id,
            relative_path=relative,
            size_bytes=size,
            mtime=mtime,
            source=source_for(
                staging=root.kind is RootKind.staging,
                relative_path=relative,
                known=self.known_sources,
            ),
        )

    def _reset_judgment(self, file: File) -> None:
        """Different content at the same path invalidates every earlier decision.

        Except a pack member's: it stays in its pack, whose decision is about the pack,
        and only its file-level evidence (the ISBN lookup) goes.
        """
        assert file.id is not None
        entry = optional_file_entry(self.session, file.id)
        file.duplicate_of_id = None
        if entry is None:  # a pack member
            row = self.session.get(IsbnResult, file.id)
            if row is not None:
                self.session.delete(row)
        else:
            assert entry.id is not None
            file.disposition = Disposition.unfiled
            entry.product_id = None
            self.session.add(entry)
            for table in _EVIDENCE_TABLES:
                key = row_key(table, file_id=file.id, entry_id=entry.id)
                row = self.session.get(table, key)
                if row is not None:
                    self.session.delete(row)
        for other in self.session.exec(
            select(File).where(col(File.duplicate_of_id) == file.id)
        ).all():
            other.disposition = Disposition.unfiled
            other.duplicate_of_id = None
            self.session.add(other)

    # -- extraction ----------------------------------------------------------

    def _extract(self, file: File, local: Path, media_type: MediaType) -> None:
        assert file.id is not None
        try:
            log_file_stage("metadata_open")
            extractor = generate_extractor(media_type, local, self.pool)
            log_file_stage("metadata_embedded")
            embedded = extractor.extract_file_metadata()
            embedded.file_id = file.id
            self.session.merge(embedded)
            log_file_stage("metadata_custom")
            custom = extractor.extract_custom_metadata()
            if custom is not None:
                custom.file_id = file.id
                self.session.merge(custom)
        except Exception as error:
            self._record_error(file, ProcessingStage.metadata, error)
            self.stats.errored += 1
            return

        try:
            if media_type is MediaType.pdf:
                self._extract_pdf_text(file, local)
            elif media_type is MediaType.text:
                log_file_stage("text")
                self._extract_plain_text(file, local)
        except Exception as error:
            self._record_error(file, ProcessingStage.text, error)
            self.stats.errored += 1

    def _extract_plain_text(self, file: File, local: Path) -> None:
        """Store a bounded prefix of the local copy as one logical page.

        Read at most 64 KiB, decode UTF-8 with an optional BOM removed, and
        replace undecodable bytes (including a partial character at the read
        boundary) with U+FFFD. Cap the resulting UTF-8 text at the same byte
        limit, dropping any final character split by that storage cap.
        """
        assert file.id is not None
        with local.open("rb") as stream:
            raw = stream.read(_PLAIN_TEXT_SAMPLE_BYTES)
        text = raw.decode("utf-8-sig", errors="replace")
        sample = text.encode("utf-8")[:_PLAIN_TEXT_SAMPLE_BYTES].decode(
            "utf-8", errors="ignore"
        )
        self.session.merge(FileText(file_id=file.id, sample_pages={"1": sample}))
        log_file_fields(pages_sampled=1)

    def _extract_pdf_text(self, file: File, local: Path) -> None:
        assert file.id is not None
        log_file_stage("pdf_open")
        fitz.TOOLS.mupdf_display_errors(False)
        fitz.TOOLS.mupdf_display_warnings(False)
        doc = fitz.open(local)
        try:
            if doc.needs_pass or doc.page_count == 0:
                return
            page_count = doc.page_count
        finally:
            doc.close()

        log_file_stage("barcodes")
        barcodes = self.pool.submit(scan_identifiers, local, _barcode_pages(page_count))
        barcode = barcodes[0] if barcodes else None
        log_file_stage("text")
        extraction = self.pool.submit(extract_text, local, _text_pages(page_count))
        pages = {str(page.page + 1): page.text for page in extraction.pages}
        log_file_fields(
            page_count=page_count,
            barcode_matched=barcode is not None,
            pages_sampled=extraction.pages_sampled,
            pages_ocr=extraction.pages_ocr,
        )

        isbn = issn = None
        if barcode is not None:
            isbn = barcode.value if barcode.kind is IdentifierKind.ISBN else None
            issn = barcode.value if barcode.kind is IdentifierKind.ISSN else None
        if isbn is None and issn is None:
            found = find_publication_identifiers("\n".join(pages.values()))
            if found:
                first = found[0]
                isbn = first.value if first.kind is IdentifierKind.ISBN else None
                issn = first.value if first.kind is IdentifierKind.ISSN else None
        if isbn is None and issn is None:
            fallback = PdfExtractor(local, self.pool)
            isbn = fallback.extract_isbn()
            if isbn is None:
                issn = fallback.extract_issn()

        self.session.merge(
            FileText(
                file_id=file.id,
                barcode=barcode.raw_value if barcode else None,
                isbn=isbn,
                issn=issn,
                sample_pages=pages,
            )
        )

    # -- bookkeeping ---------------------------------------------------------

    def _record_error(
        self, file: File, stage: ProcessingStage, error: Exception
    ) -> None:
        """Record a failure on the file's own entry; a pack member is taken out of its
        pack first, since a member has no entry to hold the error."""
        assert file.id is not None
        if file.pack_id is not None:
            self.stats.detached += 1
            log_file_fields(detached_from_pack=file.pack_id)
        entry_id = own_entry(self.session, file).id
        assert entry_id is not None
        text = record_error(self.session, entry_id, stage, error).replace(
            self._local_copy, self._share_path
        )
        self._store_error_text(entry_id, stage, text)
        log_file_fields(**{f"error_{stage.value}": text[:200]})
        mark_file_error(text)

    def _store_error_text(
        self, entry_id: int, stage: ProcessingStage, text: str
    ) -> None:
        row = self.session.get(Error, (entry_id, stage))
        if row is not None:
            row.error_text = text
            self.session.add(row)

    def _clear_errors(self, file: File) -> None:
        assert file.id is not None
        entry = optional_file_entry(self.session, file.id)
        if entry is None:  # a pack member has no entry, so no errors
            return
        assert entry.id is not None
        for stage in _SCAN_STAGES:
            clear_error(self.session, entry.id, stage)

    def _clear_scan_rows(self, file: File) -> None:
        assert file.id is not None
        entry = optional_file_entry(self.session, file.id)
        for table in _SCAN_TABLES:
            row = self.session.get(table, file.id)
            if row is not None:
                self.session.delete(row)
        if entry is not None:  # a member's text analysis is its pack's
            assert entry.id is not None
            row = self.session.get(FileTextAnalysis, entry.id)
            if row is not None:
                self.session.delete(row)
        self.session.flush()

    # -- packs ---------------------------------------------------------------

    def _pack_for(self, file: File) -> Pack | None:
        """The deepest pack whose current or original root holds the file's folder."""
        if self._pack_roots is None:
            from ..services.pack_info import pack_views

            roots: dict[int, set[tuple[str, int]]] = {}
            for pack_id, view in pack_views(self.session).items():
                places = {(view.pack.root_id, view.pack.original_root_path)}
                # A one-member pack's derived root is just that file's folder (a kept
                # one sits flat in its line folder): never join through it.
                if view.members >= 2:
                    places.add((view.root_id, view.folder))
                for root_id, folder in places:
                    if folder:  # never a whole root
                        roots.setdefault(root_id, set()).add((folder, pack_id))
            self._pack_roots = {
                root_id: sorted(found, key=lambda f: -len(PurePosixPath(f[0]).parts))
                for root_id, found in roots.items()
            }
        folder = PurePosixPath(file.relative_path).parent
        for pack_folder, pack_id in self._pack_roots.get(file.root_id, []):
            if folder == PurePosixPath(pack_folder) or folder.is_relative_to(
                pack_folder
            ):
                pack = self.session.get(Pack, pack_id)
                if pack is not None:
                    return pack
        return None

    def _auto_join(self, file: File) -> None:
        """A new file below a pack's root joins it (not a duplicate, no error)."""
        if file.pack_id is not None or file.disposition is not Disposition.unfiled:
            return  # a duplicate (or already placed)
        assert file.id is not None
        entry = optional_file_entry(self.session, file.id)
        if (
            entry is not None
            and self.session.exec(
                select(Error.entry_id).where(col(Error.entry_id) == entry.id)
            ).first()
        ):
            return  # a failed file stays on its own, where its error shows
        pack = self._pack_for(file)
        if pack is None:
            return
        join(self.session, file, pack)
        self.stats.joined += 1
        log_file_fields(joined_pack=pack.id)

    # -- hash join -----------------------------------------------------------

    def _find_moved(self, sha256: str) -> File | None:
        """A missing row with this hash whose old path is still absent."""
        candidates = self.session.exec(
            select(File)
            .where(col(File.sha256) == sha256)
            .where(col(File.missing_since).is_not(None))
            .order_by(col(File.missing_since))
        ).all()
        for candidate in candidates:
            root = self.session.get(Root, candidate.root_id)
            if (
                root is not None
                and not (Path(root.path) / candidate.relative_path).exists()
            ):
                return candidate
        return None

    def _apply_move(
        self, row: File, root: Root, relative: str, size: int, mtime: int, now: datetime
    ) -> File:
        log_file_fields(action="moved", moved_from=f"{row.root_id}:{row.relative_path}")
        assert root.id is not None
        row.root_id = root.id
        row.relative_path = relative
        row.size_bytes, row.mtime = size, mtime
        row.missing_since = None
        row.last_seen_at = now
        self.session.add(row)
        self.session.flush()
        self.stats.moved += 1
        return row

    def _join_duplicates(self, file: File) -> None:
        """Make every present copy of this content a duplicate of one winner.

        A pack member wins, then a library copy over a staging copy; among equals the
        earliest row wins. An LLM decision (`keep`, `superseded`, `discard`) and pack
        membership are never overwritten.
        """
        rows = self.session.exec(
            select(File)
            .where(col(File.sha256) == file.sha256)
            .where(col(File.missing_since).is_(None))
            .order_by(col(File.id))
        ).all()
        if len(rows) < 2:
            return

        def rank(row: File) -> tuple[int, int, int, int]:
            return duplicate_rank(
                row.pack_id,
                row.root_id,
                row.id or 0,
                self.library_root_id,
                orphan_duplicate=(
                    row.disposition is Disposition.duplicate
                    and row.duplicate_of_id is None
                ),
            )

        winner = min(rows, key=rank)
        if winner.disposition is Disposition.duplicate:
            winner.disposition = Disposition.unfiled
            winner.duplicate_of_id = None
            self.session.add(winner)
        for row in rows:
            if row is winner:
                continue
            if row.pack_id is not None:
                continue  # pack membership stands like a filing decision
            if row.disposition not in (Disposition.unfiled, Disposition.duplicate):
                continue  # an LLM decision stands
            if (
                row.disposition is Disposition.duplicate
                and row.duplicate_of_id == winner.id
            ):
                continue  # already recorded
            row.disposition = Disposition.duplicate
            row.duplicate_of_id = winner.id
            self.session.add(row)
            if row.id == file.id:
                self.stats.duplicates += 1
                log_file_fields(duplicate_of=winner.id)


def run(args: argparse.Namespace, catalog_path: Path) -> int:
    """Scan every registered root, or only `--root PATH`."""
    pool = IsolatedWorkerPool()
    try:
        with session_scope(catalog_path) as session:
            roots = list(session.exec(select(Root).order_by(col(Root.id))).all())
            library = next((r for r in roots if r.kind is RootKind.library), None)
            if library is None:
                raise UsageError("The catalog has no library root. Run `init` first.")
            if args.root is not None:
                wanted = args.root.expanduser().resolve()
                roots = [r for r in roots if Path(r.path) == wanted]
                if not roots:
                    raise UsageError(f"{wanted} is not a registered root.")

            root_paths = [root.path for root in roots]  # read while the session is open
            scanner = Scanner(
                session,
                pool,
                force=args.force,
                known_sources=known_sources(catalog_path),
            )
            scanner.library_root_id = library.id
            listings = {root.id: scanner.collect(root) for root in roots}
            total = sum(len(listing) for listing in listings.values() if listing)
            print(f"Processing {total} files...", flush=True)
            for root in roots:
                listing = listings[root.id]
                if listing is not None:
                    activity(f"Reconcile missing files: {root.path}")
                    scanner.mark_missing(root, set(listing))
            for root in roots:
                listing = listings[root.id]
                if listing is not None:
                    if root.kind is RootKind.staging:
                        scanner.note_undeclared(listing)
                    scanner.process_root(root, listing)
    finally:
        pool.close()

    s = scanner.stats
    log_call_fields(**vars(s), roots_scanned=root_paths)
    print(
        f"seen {s.seen}, skipped {s.skipped}, processed {s.processed}, "
        f"moved {s.moved}, duplicates {s.duplicates}, missing {s.missing}, "
        f"errors {s.errored}"
        + (f", joined a pack {s.joined}" if s.joined else "")
        + (f", taken out of their pack {s.detached}" if s.detached else "")
    )
    for path in s.unreachable_roots:
        print(f"warning: root {path} is unreachable; its files were not marked missing")
    for folder, count in s.undeclared_folders.items():
        print(
            f"warning: inbox folder {folder!r} ({count} files) is not a declared "
            "intake; its files are recorded as manual, and searches take its name for "
            f"a product's. If it is an intake, run `intake add {folder}`."
        )
    return 0
