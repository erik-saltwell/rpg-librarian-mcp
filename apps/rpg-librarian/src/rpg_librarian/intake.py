"""Which intake brought a file into the catalog.

A file's `source` is recorded once, when its catalog row is first created, and never
changes afterwards: moving it into the library keeps the row and so keeps the source.
The intake time is the row's `created_at` (when the file was first seen).

A file found in a staging root (the inbox) gets the name of the first folder below that
root when the name is known: a registered sync source (which publishes into
`inbox/<source>/`) or a declared intake name (see `rpg-librarian intake add`). Anything
else, including files at the inbox root, folders dropped by hand and files that appear
directly in the library, is `manual`.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath

MANUAL = "manual"


def registry_path(catalog: Path) -> Path:
    return catalog.parent / "imports" / "sources.json"


def known_sources(catalog: Path) -> frozenset[str]:
    """Registered sync sources plus declared intake names, read without side effects."""
    path = registry_path(catalog)
    if not path.is_file():
        return frozenset()
    data = json.loads(path.read_text())
    return frozenset(data.get("sources", {})) | frozenset(data.get("intakes", []))


def source_for(*, staging: bool, relative_path: str, known: frozenset[str]) -> str:
    if staging:
        parts = PurePosixPath(relative_path).parts
        if len(parts) > 1 and parts[0] in known:
            return parts[0]
    return MANUAL
