"""Second-chance queries: an item's names without the clutter files carry.

A strict catalog search matches every word, so "Moonbase Blues 1E B&W v1" finds nothing
where "Moonbase Blues" finds the product. Cleaned names are looser than the names they
come from ("The Wilds" also finds "Into the Wilds"), so what they find is kept only when
`CleanedNames.matches` says the hit has one of those names.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from .queries import (
    MAX_ATTEMPTS,
    FileContext,
    comparable_name,
    is_generic,
    try_queries,
    words_of,
)

_BRACKETED = re.compile(r"\[[^\]]*\]|\([^)]*\)|\{[^}]*\}")
_EXTENSION = re.compile(r"\.(pdf|docx?|indd|qxd|qxp|p65)\b", re.IGNORECASE)
_AUTHORING_TOOL = re.compile(r"^microsoft word\s*-\s*", re.IGNORECASE)
# A publisher's or a list's number before the name: "5713 - Psychotrope", "S01-20 ...".
_LEADING_CODE = re.compile(
    r"^\s*(?:[A-Z]{0,4}\d{2,5}(?:-\d+)?[\s\-.]+)(?=\D*[A-Za-z]{3})"
)
# How a file was made, wherever the name says it.
_FORMAT = re.compile(
    r"\b(?:hyperlinked|bookmarked|linked|layered|unlayered|e-?book|oef|"
    r"print(?:er)?[ -]friendly|b&w|b/w|bw|colou?r|high ?res|low ?res|"
    r"[vr]\d+(?:\.\d+)*[a-z]?|\d{8}|(?:19|20)\d\d-\d\d-\d\d|[0-9a-f]{12,})(?!\w)",
    re.IGNORECASE,
)
# What part or printing of the product it is, only at the end of a name.
_TRAILING = re.compile(
    r"[\s\-,:]+(?:and|final|letter|a4|web|digital|spreads|pages|pamphlet|errata|"
    r"core ?book|core rule ?book|core rules|rule ?book|(?:19|20)\d\d|"
    r"\d{1,2} ?e|(?:\d(?:st|nd|rd|th)|revised|deluxe) edition)\s*$",
    re.IGNORECASE,
)
# Where a name divides into parts: a spaced hyphen or dash, a colon, "~" or "|".
# A sanitized filename has "- " for ": ".
_PARTS = re.compile(r"\s+[-\u2013\u2014~|]+\s+|\s*[:|~\u2013\u2014]\s+|(?<=\w)-\s+")
_ARTICLES = frozenset({"the", "a", "an", "s"})  # "s": a possessive, once split
_MIN_LENGTH = 4


@dataclass(frozen=True, slots=True)
class CleanedNames:
    queries: tuple[str, ...]  # to search for, best first
    names: frozenset[str]  # comparable forms a hit may have
    line: str  # comparable form of the folder above the product: usually its game line

    def matches(self, hit: str) -> bool:
        """Whether a hit has one of the item's names: as its whole title, or as whole
        parts of it ("Shadowrun Legends: Psychotrope"). The game line's name counts only
        as a whole title, since every product of the line has it as a part."""
        parts = [part for p in _split(hit) if (part := _comparable(p))]
        whole = " ".join(parts)
        runs = {
            " ".join(parts[start:end])
            for start in range(len(parts))
            for end in range(start + 1, len(parts) + 1)
        }
        return whole in self.names or bool((runs - {self.line}) & self.names)


def cleaned_names(context: FileContext, already: Sequence[str] = ()) -> CleanedNames:
    """The cleaned names of an item, leaving out queries already tried."""
    if context.pack is not None:
        titles, stem = [], context.pack.root_folder
        line, product = context.pack.parent_folder, ""
    else:
        titles = [context.title or ""]
        stem = PurePosixPath(context.relative_path).stem
        line, product = (*context.folders[:2], "", "")[:2]
    # The line must not itself be one of the names a search is made for.
    line_name = _clean(line)
    last = _last_part(stem)
    candidates = [
        *(_clean(title) for title in titles),
        _clean(stem),
        # One word alone ("Hourglass") is too loose to search for without its line.
        last if " " in last or not last else f"{line_name} {last}".strip(),
        _clean(product),
        _last_part(product) if " " in _last_part(product) else "",
    ]
    usable = [c for c in candidates if len(c) >= _MIN_LENGTH and not is_generic(c)]
    line_words = _comparable(line_name)
    names = {_comparable(name) for name in (*usable, last) if not is_generic(name)}
    tried = {query.casefold() for query in already}
    queries: dict[str, str] = {}
    for query in usable:
        if query.casefold() not in tried:
            queries.setdefault(query.casefold(), query)
    ordered = tuple(queries.values())[:MAX_ATTEMPTS]
    return CleanedNames(ordered, frozenset(names - {""}), line_words)


def search_names[T](
    exact: Sequence[str],
    cleaned: CleanedNames,
    attempt: Callable[[str], Sequence[T]],
    name_of: Callable[[T], str],
) -> tuple[str, Sequence[T]]:
    """Try an item's own names, then its cleaned ones, keeping only hits that match.
    Return (query used, results), as `try_queries` does."""
    used, found = try_queries(list(exact), attempt) if exact else ("", ())
    if found:
        return used, found
    for query in cleaned.queries:
        used = query
        if found := [hit for hit in attempt(query) if cleaned.matches(name_of(hit))]:
            return used, found
    return used, ()


def _split(name: str) -> list[str]:
    return _PARTS.split(_BRACKETED.sub(" ", name.replace("_", " ")))


def _last_part(name: str) -> str:
    """The last part of a name that has more than one, cleaned: "Hourglass" of "Delta
    Green - Adv - Hourglass"."""
    parts = [part for p in _split(name) if (part := _clean(p))]
    return parts[-1] if len(parts) > 1 and not is_generic(parts[-1]) else ""


def _clean(name: str) -> str:
    text = _BRACKETED.sub(" ", name.replace("_", " "))
    text = _AUTHORING_TOOL.sub("", _EXTENSION.sub(" ", text).strip())
    text = _FORMAT.sub(" ", _LEADING_CODE.sub("", text))
    while (shorter := _TRAILING.sub("", text.rstrip(" -,:"))) != text:
        text = shorter
    return " ".join(words_of(text).split())


def _comparable(name: str) -> str:
    """For equality: no articles, no plural "s", so "Casefiles" equals "Casefile"."""
    words = [w for w in comparable_name(words_of(name)).split() if w not in _ARTICLES]
    return " ".join(w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words)
