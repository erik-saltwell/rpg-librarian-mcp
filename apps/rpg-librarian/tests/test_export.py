from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from sqlmodel import col, select

from rpg_librarian.__main__ import build_parser
from rpg_librarian.commands import export, init
from rpg_librarian.db import session_scope
from rpg_librarian.errors import UsageError
from rpg_librarian.infrastructure.job_lock import catalog_job_lock
from rpg_librarian.model import (
    Disposition,
    Entry,
    EntryType,
    ExportRecord,
    File,
    Product,
    ProductLine,
    ProductType,
    Root,
    RootKind,
)


def _seed_filed_library(tmp_path: Path) -> tuple[Path, Path]:
    """Create a catalog with two settled kept files in the library root."""
    library = tmp_path / "library"
    library.mkdir()
    catalog = tmp_path / "catalog.db"
    parser = build_parser()
    init_args = parser.parse_args(
        ["init", "--catalog", str(catalog), "--library", str(library)]
    )
    assert init.run(init_args, catalog) == 0

    with session_scope(catalog) as session:
        root = session.exec(
            select(Root).where(col(Root.kind) == RootKind.library)
        ).one()
        assert root.id is not None
        games = session.exec(
            select(ProductType).where(col(ProductType.name) == "games")
        ).one()
        assert games.id is not None
        line = ProductLine(product_type_id=games.id, name="Shadowdark")
        session.add(line)
        session.flush()
        assert line.id is not None
        product = Product(product_line_id=line.id, name="Core Rules")
        session.add(product)
        session.flush()
        assert product.id is not None

        for name, payload in [
            ("shadowdark-core.pdf", b"core-rules-bytes"),
            ("shadowdark-quickstart.pdf", b"quickstart-bytes"),
        ]:
            rel = f"games/Shadowdark/Core Rules/{name}"
            disk = library / rel
            disk.parent.mkdir(parents=True, exist_ok=True)
            disk.write_bytes(payload)
            stat = disk.stat()
            file_row = File(
                root_id=root.id,
                relative_path=rel,
                size_bytes=len(payload),
                mtime=int(stat.st_mtime),
                sha256=hashlib.sha256(payload).hexdigest(),
                disposition=Disposition.keep,
                subpath=name,
                source="mouse",
            )
            session.add(file_row)
            session.flush()
            assert file_row.id is not None
            session.add(
                Entry(
                    type=EntryType.file,
                    file_id=file_row.id,
                    product_id=product.id,
                )
            )

    return catalog, library


def _export_all(catalog: Path, destination: Path) -> int:
    parser = build_parser()
    args = parser.parse_args(["export", str(destination), "--all"])
    return export.run(args, catalog)


def _clear_records(catalog: Path, destination: Path, *, dry_run: bool = False) -> int:
    parser = build_parser()
    argv = ["clear-export-records", str(destination)]
    if dry_run:
        argv.append("--dry-run")
    args = parser.parse_args(argv)
    return export.clear_records(args, catalog)


def _records_for(catalog: Path, destination: Path) -> list[ExportRecord]:
    key = str(destination.expanduser().resolve())
    with session_scope(catalog, migrate=False) as session:
        return list(
            session.exec(
                select(ExportRecord).where(col(ExportRecord.destination) == key)
            ).all()
        )


def test_clear_export_records_clears_only_target_and_allows_reexport(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog, _ = _seed_filed_library(tmp_path)
    out_a = tmp_path / "out_a"
    out_b = tmp_path / "out_b"

    assert _export_all(catalog, out_a) == 0
    assert _export_all(catalog, out_b) == 0
    assert len(_records_for(catalog, out_a)) == 2
    assert len(_records_for(catalog, out_b)) == 2
    capsys.readouterr()

    # Dry run reports count and deletes nothing.
    assert _clear_records(catalog, out_a, dry_run=True) == 0
    dry_out = capsys.readouterr().out
    assert "dry run: would clear 2 export records" in dry_out
    assert len(_records_for(catalog, out_a)) == 2
    assert len(_records_for(catalog, out_b)) == 2

    # Real run clears only out_a and leaves files on disk intact.
    assert _clear_records(catalog, out_a) == 0
    out = capsys.readouterr().out
    assert "cleared 2 export records" in out
    assert len(_records_for(catalog, out_a)) == 0
    assert len(_records_for(catalog, out_b)) == 2
    copied_core = out_a / "games/Shadowdark/Core Rules/shadowdark-core.pdf"
    copied_qs = out_a / "games/Shadowdark/Core Rules/shadowdark-quickstart.pdf"
    assert copied_core.is_file()
    assert copied_qs.is_file()

    # Remove one exported file, keep the other: next export re-copies the missing
    # file, re-records the already-present identical file, and restores both rows.
    copied_core.unlink()
    assert _export_all(catalog, out_a) == 0
    reexport_out = capsys.readouterr().out
    assert "exported 1" in reexport_out
    assert "already present 1" in reexport_out
    assert copied_core.is_file()
    assert len(_records_for(catalog, out_a)) == 2


def test_clear_export_records_normalizes_path_and_handles_deleted_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog, _ = _seed_filed_library(tmp_path)
    out_dir = tmp_path / "outbox"
    assert _export_all(catalog, out_dir) == 0
    assert len(_records_for(catalog, out_dir)) == 2

    # Remove the folder from disk before clearing its catalog records.
    for path in sorted(out_dir.rglob("*"), reverse=True):
        if path.is_file():
            path.unlink()
        else:
            path.rmdir()
    out_dir.rmdir()
    assert not out_dir.exists()

    # Relative path with trailing slash still resolves to the stored key.
    monkeypatch.chdir(tmp_path)
    assert _clear_records(catalog, Path("./outbox/")) == 0
    assert len(_records_for(catalog, out_dir)) == 0


def test_clear_export_records_reports_known_destinations_when_none_match(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog, _ = _seed_filed_library(tmp_path)
    out_dir = tmp_path / "outbox"
    assert _export_all(catalog, out_dir) == 0
    capsys.readouterr()

    typo = tmp_path / "outbx"
    assert _clear_records(catalog, typo) == 0
    out = capsys.readouterr().out
    assert f"no export records for {typo.resolve()}" in out
    assert f"{out_dir.resolve()} (2 records)" in out
    assert len(_records_for(catalog, out_dir)) == 2


def test_clear_export_records_respects_job_lock_except_dry_run(
    tmp_path: Path,
) -> None:
    catalog, _ = _seed_filed_library(tmp_path)
    out_dir = tmp_path / "outbox"
    assert _export_all(catalog, out_dir) == 0

    with catalog_job_lock(catalog):
        assert _clear_records(catalog, out_dir, dry_run=True) == 0
        with pytest.raises(UsageError, match="Another batch, source sync or import"):
            _clear_records(catalog, out_dir, dry_run=False)
    assert len(_records_for(catalog, out_dir)) == 2
