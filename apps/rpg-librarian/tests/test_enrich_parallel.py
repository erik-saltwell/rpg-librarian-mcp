from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from sqlmodel import col, select

from rpg_librarian import progress
from rpg_librarian.__main__ import build_parser
from rpg_librarian.commands import enrich, init
from rpg_librarian.db import readonly_connection, session_scope
from rpg_librarian.enrichment.parallel import _WORKERS, split
from rpg_librarian.model import (
    Disposition,
    Entry,
    EntryType,
    File,
    FileText,
    FileTextAnalysis,
    Root,
    RootKind,
)
from rpg_librarian_tools.files import MediaType


def _seed_catalog_with_text_samples(tmp_path: Path, count: int = 8) -> Path:
    """Create a catalog with `count` PDF files that have empty text samples
    (so `text_analysis` writes rows without hitting any external LLM API)."""
    library = tmp_path / "library"
    library.mkdir()
    catalog = tmp_path / "catalog.db"
    parser = build_parser()
    assert (
        init.run(
            parser.parse_args(
                ["init", "--catalog", str(catalog), "--library", str(library)]
            ),
            catalog,
        )
        == 0
    )

    with session_scope(catalog) as session:
        root = session.exec(
            select(Root).where(col(Root.kind) == RootKind.library)
        ).one()
        assert root.id is not None
        for idx in range(count):
            rel = f"inbox/book_{idx:02d}.pdf"
            disk = library / rel
            disk.parent.mkdir(parents=True, exist_ok=True)
            payload = f"pdf-bytes-{idx}".encode()
            disk.write_bytes(payload)
            stat = disk.stat()
            file_row = File(
                root_id=root.id,
                relative_path=rel,
                size_bytes=len(payload),
                mtime=int(stat.st_mtime),
                sha256=hashlib.sha256(payload).hexdigest(),
                media_type=MediaType.pdf,
                disposition=Disposition.unfiled,
                source="vault20",
            )
            session.add(file_row)
            session.flush()
            assert file_row.id is not None
            session.add(FileText(file_id=file_row.id, sample_pages={"1": "   "}))
            session.add(
                Entry(
                    type=EntryType.file,
                    file_id=file_row.id,
                )
            )
    return catalog


def test_enrich_cli_parallel_defaults_on_and_opt_out():
    parser = build_parser()
    assert parser.parse_args(["enrich"]).parallel is True
    assert parser.parse_args(["enrich", "--parallel"]).parallel is True
    assert parser.parse_args(["enrich", "--no-parallel"]).parallel is False
    assert parser.parse_args(["enrich", "--repair"]).parallel is True


def test_split_parallelizes_dtrpg_and_text_analysis():
    assert _WORKERS["dtrpg"] == 4
    assert _WORKERS["text_analysis"] == 4

    ta_jobs = split("text_analysis", list(range(10)))
    assert len(ta_jobs) == 4
    assert sorted(eid for job in ta_jobs for eid in job.entry_ids) == list(range(10))

    # Fewer entries than workers creates only as many jobs as entries.
    small_jobs = split("text_analysis", [1, 2])
    assert len(small_jobs) == 2

    # Single-worker sources stay at 1 process.
    assert len(split("rpggeek", list(range(10)))) == 1
    assert len(split("google", list(range(10)))) == 1
    assert len(split("isbn", list(range(10)))) == 1


def test_enrich_parallel_text_analysis_writes_all_rows_and_uses_wal(tmp_path: Path):
    catalog = _seed_catalog_with_text_samples(tmp_path, count=8)
    parser = build_parser()
    args = parser.parse_args(
        ["enrich", "--catalog", str(catalog), "--source", "text_analysis"]
    )
    assert args.parallel is True
    assert enrich.run(args, catalog) == 0

    with session_scope(catalog) as session:
        rows = session.exec(select(FileTextAnalysis)).all()
        assert len(rows) == 8

    # WAL mode enabled and readonly_connection reads cleanly.
    with sqlite3.connect(catalog) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "wal"
    with readonly_connection(catalog) as ro:
        assert ro.execute("SELECT count(*) FROM file_text_analysis").fetchone()[0] == 8


def test_enrich_parallel_respects_limit_and_batch_progress(tmp_path: Path):
    catalog = _seed_catalog_with_text_samples(tmp_path, count=8)
    progress_file = tmp_path / "enrich-progress.json"
    progress.configure(progress_file)
    try:
        parser = build_parser()
        args = parser.parse_args(
            [
                "enrich",
                "--catalog",
                str(catalog),
                "--source",
                "text_analysis",
                "--limit",
                "5",
            ]
        )
        assert enrich.run(args, catalog) == 0
    finally:
        # Reset module-global progress state for subsequent tests.
        progress._path = None
        progress._owner = None

    with session_scope(catalog) as session:
        rows = session.exec(select(FileTextAnalysis)).all()
        assert len(rows) == 5

    snap = json.loads(progress_file.read_text())
    assert snap["completed"] == 5
    assert snap["total"] == 5
    assert "text_analysis" in snap["detail"]


def test_enrich_no_parallel_and_repair_preview_still_work(tmp_path: Path):
    catalog = _seed_catalog_with_text_samples(tmp_path, count=4)
    parser = build_parser()

    # Repair preview must succeed even though --parallel defaults to True.
    preview_args = parser.parse_args(["enrich", "--catalog", str(catalog), "--repair"])
    assert enrich.run(preview_args, catalog) == 0

    # Sequential opt-out still works cleanly.
    seq_args = parser.parse_args(
        [
            "enrich",
            "--catalog",
            str(catalog),
            "--source",
            "text_analysis",
            "--no-parallel",
        ]
    )
    assert enrich.run(seq_args, catalog) == 0
    with session_scope(catalog) as session:
        assert len(session.exec(select(FileTextAnalysis)).all()) == 4


def test_eligible_handles_more_than_sqlite_max_variables(tmp_path: Path):
    catalog = _seed_catalog_with_text_samples(tmp_path, count=3)
    huge_ids = list(range(1, 40_000))
    with session_scope(catalog) as session:
        found = enrich._eligible(
            session, enrich.SOURCES["text_analysis"], False, huge_ids
        )
        assert len(found) == 3
