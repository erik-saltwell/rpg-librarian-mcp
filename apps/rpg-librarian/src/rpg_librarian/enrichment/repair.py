"""Which saved searches `enrich --repair` redoes.

Queries once included the inbox folder of the intake a file came from, so every file
from the "mouse" intake could be looked up as "mouse", and its row holds unrelated
products. The files have been filed since, so the row's saved query is what shows it.
"""

from __future__ import annotations

from collections.abc import Collection
from pathlib import PurePosixPath

from ..intake import MANUAL
from ..paths import TRASH_DIRNAME
from .queries import FileContext, comparable_name, words_of


def names_intake(
    saved_query: str, context: FileContext, current_queries: Collection[str]
) -> bool:
    """Whether a saved query was built from the name of the entry's intake.

    Never for a query today's code would send, so a real "Mouse Guard" is left alone
    and a repaired row is not redone. Nor when the item's own names have the word too.
    """
    if saved_query in current_queries or is_trashed(context):
        return False
    saved = _words(saved_query)
    intakes = [_words(name) for name in context.sources if name != MANUAL]
    if saved in intakes:
        return True
    own = _own_names(context)
    return any(
        name and f" {name} " in f" {saved} " and f" {name} " not in own
        for name in intakes
    )


def is_trashed(context: FileContext) -> bool:
    return PurePosixPath(context.relative_path).parts[:1] == (TRASH_DIRNAME,)


def _own_names(context: FileContext) -> str:
    names = [context.title or "", context.isbn or ""]
    if context.pack is not None:
        pack = context.pack
        names += [pack.root_folder, pack.parent_folder, *pack.member_titles]
    else:
        names += [PurePosixPath(context.relative_path).stem, *context.folders]
    return " " + "  ".join(_words(name) for name in names) + " "


def _words(name: str) -> str:
    return comparable_name(words_of(name))
