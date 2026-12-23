"""Deterministic search queries for a file. No LLM is involved, and every query
is stored with its results so it can be inspected."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from ..paths import TRASH_DIRNAME

_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SEPARATORS = re.compile(r"[_\-\s]+")
_PUNCTUATION = re.compile(r"[^\w\s]")
# A title ending in a file extension ("interior.indd") is a tool artifact, not a title.
_EXTENSION_SUFFIX = re.compile(r"\.[A-Za-z0-9]{2,5}$")
# DriveThruRPG downloads carry the order id in the filename: "Play_Dirty_(8113103)".
_STORE_ORDER_ID = re.compile(r"\s*\(\d{6,}\)")
_MIN_QUERY_LENGTH = 3
MAX_ATTEMPTS = 4  # requests per file per source, at most
# A pack is the first folders below the root: `<type>/<line>/<product>` in the library,
# `<game>/<pack>/<section>` in a dump. Deeper folders split one pack into many.
PACK_DEPTH = 3
_MAX_PACK_QUERY_WORDS = 16
# Names that say what kind of thing something is, not which product it is: a category
# or section folder, or a title left behind by a layout tool. Searched for alone, one
# matches the same unrelated products for every file that has it. Compared by
# `is_generic`, so case, punctuation, and numbers ("Page 01") do not matter.
GENERIC_NAMES = frozenset(
    {
        "3d", "acdsee print job", "adobe photoshop pdf", "adventure", "adventures",
        "adventures and scenarios", "art", "artwork", "assets", "audio", "battle maps",
        "battlemaps", "bonus", "book", "books", "bw", "character sheet",
        "character sheets", "color", "colour", "core", "core book", "core rulebook",
        "core rulebooks", "core rules", "cover", "day", "document", "document1",
        "download", "downloads", "extras", "fantasy grounds", "files", "foundry",
        "full page fax print", "full page photo", "game", "games", "generic",
        "gm screen", "grid", "gridded", "gridless", "handout", "handouts", "hd",
        "images", "inbox", "instructions", "interior", "jpeg", "jpg", "layout",
        "manual", "map", "maps", "microsoft word document1", "miniatures", "minis",
        "misc", "models", "modules", "music", "new folder", "night", "no grid", "other",
        "page", "pages", "pdf", "pdfs", "player and gm aids", "png",
        "powerpoint presentation", "preview", "previews", "print", "resources",
        "roll20", "rpg", "rpgs", "rulebook", "rules", "scenarios", "sd", "settings",
        "settings and sourcebooks", "sfx", "sound effects", "sourcebooks", "stl",
        "stls", "supplements", "system", "system agnostic", "systems", "textures",
        "tiles", "title", "token", "tokens", "untitled", "various", "vtt", "webp",
    }
)  # fmt: skip


@dataclass(frozen=True, slots=True)
class PackFacts:
    """What identifies a pack: its root folder's name and its parent's (the pack's
    identity is collective), and the embedded titles of its member PDFs. Both names
    come from `product_folders`, so either is "" when no folder names a product."""

    root_folder: str
    parent_folder: str
    member_titles: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FileContext:
    """What `enrich` knows about one entry, loaded from the catalog: a file, or a pack
    (`pack` set, `file_id` None, `relative_path` its current root folder, and
    `sample_pages` its members' pooled text)."""

    file_id: int | None
    entry_id: int  # the key of entry-keyed evidence; see `entries.row_key`
    path: str  # absolute, for logging
    relative_path: str
    title: str | None = None
    isbn: str | None = None
    media_type: str | None = None  # the `MediaType` value, e.g. "pdf"
    # Physical PDF page samples or one logical plain-text sample at "1".
    # None: the file has no `file_text` row (unsupported media, or unreadable).
    sample_pages: dict[str, str] | None = None
    pack: PackFacts | None = None
    library: bool = False  # in the library root, whose top folder is a product type
    sources: frozenset[str] = frozenset()  # the intakes it came from

    @property
    def folders(self) -> tuple[str, ...]:
        """The folders above this file that can name its product, from the top down."""
        return product_folders(
            str(PurePosixPath(self.relative_path).parent),
            library=self.library,
            sources=self.sources,
        )


def product_folders(
    folder: str, *, library: bool, sources: Collection[str]
) -> tuple[str, ...]:
    """The parts of a root-relative folder that can name a product, from the top down.

    Every query takes its folder names from here. Left out are the folders this
    application made (the library's type folder, an inbox source's folder, everything
    under `.trash/`), hidden folders, and generic folders above the first real name
    ("Systems/City of Mist"). Generic folders below it stay: they are sections of a
    product, which some queries use.
    """
    parts = PurePosixPath(folder).parts
    if parts[:1] == (TRASH_DIRNAME,):
        return ()
    if library:
        parts = parts[1:]
    else:  # a dump can hold the source's folder again, or spell it "Mouse"
        names = {source.casefold() for source in sources}
        while parts and parts[0].casefold() in names:
            parts = parts[1:]
    named = [part for part in parts if not part.startswith(".")]
    while named and is_generic(named[0]):
        named.pop(0)
    return tuple(named)


def is_generic(name: str) -> bool:
    """Whether a folder name, title, or filename stem cannot identify a product: it is
    one of `GENERIC_NAMES` or empty, once numbers are left out."""
    for spelling in (name, words_of(name)):  # "PowerPoint", and "CoreRules" split
        words = [w for w in comparable_name(spelling).split() if not w.isdigit()]
        if not words or " ".join(words) in GENERIC_NAMES:
            return True
    return False


def _words(text: str) -> str:
    return _SEPARATORS.sub(" ", _CAMEL_BOUNDARY.sub(" ", text)).strip()


def _stem_words(relative_path: str) -> str:
    return _words(_STORE_ORDER_ID.sub("", PurePosixPath(relative_path).stem))


def _usable_title(title: str | None) -> str:
    cleaned = (title or "").strip()
    junk = _EXTENSION_SUFFIX.search(cleaned) or is_generic(cleaned)
    return "" if junk else cleaned


def is_product_document(context: FileContext) -> bool:
    """A file that can itself be a product's book or sheet: a PDF that is not an `.ai`.

    Audio, meshes, images, plain text, and `.ai` maps are pieces of a pack. Searching
    for one by its own name ("Battle 1", "Handle_Long") finds unrelated products, and
    the top-level folder of a pack is often a category ("system agnostic", "Maps"),
    not a product, so a strict catalog search cannot use it. Google looks such files
    up by their pack instead (`pack_query`).
    """
    if context.pack is not None:
        return False
    return context.media_type == "pdf" and not context.relative_path.lower().endswith(
        ".ai"
    )


def top_level_folder(context: FileContext) -> str:
    return _words(context.folders[0]) if context.folders else ""


def _specific(name: str, folders: Sequence[str]) -> str:
    """A name fit to search for alone, else that name with the nearest folder that
    names something ("Fading Suns Character Sheet"), else ""."""
    if not is_generic(name):
        return name
    folder = next((f for f in reversed(folders) if not is_generic(f)), None)
    return folder_words([folder, name]) if folder else ""


def name_query(context: FileContext) -> str:
    """The embedded title, else the filename stem with its parent folder name."""
    title = _usable_title(context.title)
    if title:
        return title
    stem = _stem_words(context.relative_path)
    parent = _words(context.folders[-1]) if context.folders else ""
    # Skip a parent folder that only repeats the filename (or the other way round).
    repeats = (
        parent.casefold() in stem.casefold() or stem.casefold() in parent.casefold()
    )
    return " ".join(part for part in (stem, "" if repeats else parent) if part)


def pack_query(context: FileContext) -> str:
    """The pack a non-document file belongs to, as one query shared by all its files.

    The words of the first `PACK_DEPTH` product folders, without store order ids or
    repeated words: "Heart The City Beneath/Heart The City Beneath - Map Set" becomes
    "Heart The City Beneath Map Set". Empty for a file whose folders name no product.
    """
    return folder_words(context.folders[:PACK_DEPTH])


def folder_words(folders: Sequence[str]) -> str:
    """The words of some folder names, in order, without store order ids or repeated
    words, capped at a query's length: "Heart The City Beneath", "Heart The City Beneath
    - Map Set" give "Heart The City Beneath Map Set"."""
    words: list[str] = []
    seen: set[str] = set()
    for folder in folders:
        for word in _words(_STORE_ORDER_ID.sub("", folder)).split():
            if word.casefold() not in seen:
                seen.add(word.casefold())
                words.append(word)
    return " ".join(words[:_MAX_PACK_QUERY_WORDS])


def words_of(name: str) -> str:
    """A folder or file name as plain words (camel case and separators split)."""
    return _words(_STORE_ORDER_ID.sub("", name))


def pack_ladder(pack: PackFacts) -> list[str]:
    """Queries for a strict catalog search for a pack: its root folder's name (with its
    parent's when it is only "Maps"), then its member PDFs' embedded titles. The parent
    is never searched for alone: it is usually a game line, whose products are not this
    pack. File stems are never used: a pack's files have no identity of their own."""
    return _ladder(
        [
            _specific(words_of(pack.root_folder), [pack.parent_folder]),
            *(_usable_title(title) for title in pack.member_titles),
        ]
    )


def _ladder(candidates: Sequence[str]) -> list[str]:
    stripped = (candidate.strip() for candidate in candidates)
    return list(dict.fromkeys(c for c in stripped if len(c) >= _MIN_QUERY_LENGTH))


def pack_google_query(pack: PackFacts) -> str:
    """The Google query for a pack: its parent's and root folder's words."""
    return folder_words([f for f in (pack.parent_folder, pack.root_folder) if f])


def comparable_name(name: str) -> str:
    """A name reduced for equality checks: case, punctuation, and `&` versus `and`
    are ignored, so "Blood & Bone" and "Blood and Bone" compare equal."""
    folded = name.casefold().replace("&", " and ")
    return " ".join(_PUNCTUATION.sub(" ", folded).split())


def name_ladder(context: FileContext) -> list[str]:
    """Queries for a strict catalog search: the embedded title, then the filename stem.

    DriveThruRPG and RPGGeek match on *every* word, so a query padded with an author
    or a folder finds nothing where the bare product name finds it. A folder is added
    only to a stem that means nothing without one ("Character Sheet"), and is never
    searched for alone: that always finds something, but the same something for every
    file below it, which reads as a match and is not one. Empty when nothing about the
    file can identify it.
    """
    return _ladder(
        [
            _usable_title(context.title),
            _specific(_stem_words(context.relative_path), context.folders),
        ]
    )


def try_queries[T](
    queries: list[str], attempt: Callable[[str], Sequence[T]]
) -> tuple[str, Sequence[T]]:
    """Run queries in order until one has results; return (query used, results).

    Stops after `MAX_ATTEMPTS`. With no hits, returns the last query tried and an
    empty result, so the caller can record what was searched.
    """
    used, found = queries[0], ()
    for query in queries[:MAX_ATTEMPTS]:
        used, found = query, attempt(query)
        if found:
            break
    return used, found


def google_query(context: FileContext) -> str:
    """An identified ISBN, else the name query.

    For a product document the top-level folder (nearly always the product or line) is
    appended when the query does not already contain it: Google tolerates extra words,
    and it rescues generic or junk titles ("Series Worksheet", "Sheet1-1"). Empty when
    nothing about the file can identify it.
    """
    if context.isbn:
        return context.isbn
    query = name_query(context)
    folder = top_level_folder(context)
    if (
        is_product_document(context)
        and folder
        and folder.casefold() not in query.casefold()
    ):
        query = f"{query} {folder}"
    return "" if is_generic(query) else query
