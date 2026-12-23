from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Callable, Coroutine, Sequence
from typing import Any

from rpg_librarian_tools.errors import (
    AuthenticationError,
    RateLimitError,
    RequestRefusedError,
)
from rpg_librarian_tools.rpggeek import Candidate, get_product, search

from ..model import ProcessingStage, RpggeekResult
from ..observability import log_file_fields, log_file_stage
from ..progress import warning
from .base import FatalSourceError
from .cleaned import CleanedNames, cleaned_names, search_names
from .queries import (
    FileContext,
    comparable_name,
    is_product_document,
    name_ladder,
    pack_ladder,
)

_ENV = "RPGGEEK_BEARER_TOKEN"
_CANDIDATES = 5
_MAX_DESCRIPTION = 1000
_DETAIL_LIMIT = 3  # product lookups per file, at most
# Seconds to wait before asking again after each refusal in a row. RPGGeek has refused
# a request in the middle of a long run and accepted the same token later, so one
# refusal does not mean the token is bad. After the last wait, the source stops.
_REFUSAL_WAITS = (30.0, 120.0, 300.0)
_LONGEST_WAIT = 600.0  # the most a `Retry-After` header can ask for


class RpggeekSource:
    """RPGGeek search for product documents (PDFs): by ISBN, then by name.

    The first candidate always carries its product details (publishers, designers,
    systems), and so does any other candidate whose name equals the query, up to
    `_DETAIL_LIMIT`. Ranking often puts a different product first (a newer edition, a
    namesake), so an exact name match earns a lookup wherever it ranks. The rest carry
    only id, name, and year, which keeps most files to a search plus one lookup. The
    LLM session still sees every candidate and makes the call.
    """

    name = "rpggeek"
    stage = ProcessingStage.rpggeek
    table = RpggeekResult

    def unavailable_reason(self) -> str | None:
        # RPGGeek now rejects unauthenticated calls, so the token is required.
        return None if os.environ.get(_ENV) else f"{_ENV} is not set"

    def begin_run(self) -> None:
        pass

    def wants(self, context: FileContext) -> bool:
        return is_product_document(context) or context.pack is not None

    def queries(self, context: FileContext) -> list[str]:
        exact, cleaned = self._names(context)
        return [*exact, *cleaned.queries]

    def _names(self, context: FileContext) -> tuple[list[str], CleanedNames]:
        ladder = pack_ladder(context.pack) if context.pack else name_ladder(context)
        exact = [q for q in (context.isbn, *ladder) if q]
        return exact, cleaned_names(context, exact)

    def fetch(self, context: FileContext) -> RpggeekResult | None:
        token = os.environ.get(_ENV)
        exact, cleaned = self._names(context)
        refusals: list[dict[str, Any]] = []
        if (
            not exact and not cleaned.queries
        ):  # nothing identifies it; recorded, so it is not asked again
            return RpggeekResult(query="", results=[])
        try:
            query, candidates = search_names(
                exact,
                cleaned,
                lambda q: _patiently(
                    f"search {q!r}",
                    lambda: search(q, _CANDIDATES, bearer_token=token),
                    refusals,
                ),
                lambda candidate: candidate.name,
            )
            results: list[dict] = [
                {
                    "rpggeek_id": c.rpggeek_id,
                    "name": c.name,
                    "year_published": c.year_published,
                }
                for c in candidates
            ]
            for index in _detail_targets(query, candidates):
                try:
                    item = candidates[index].rpggeek_id
                    details = _patiently(
                        f"product {item}",
                        lambda item=item: get_product(item, bearer_token=token),
                        refusals,
                    )
                except ValueError:
                    continue  # the candidate vanished between search and lookup
                results[index] |= {
                    "description": (details.description or "")[:_MAX_DESCRIPTION],
                    "systems": list(details.systems),
                    "categories": list(details.categories),
                    "designers": list(details.designers),
                    "publishers": list(details.publishers),
                }
        except (AuthenticationError, RateLimitError) as error:
            raise FatalSourceError(
                f"{error} (after {len(refusals)} refusals in this lookup)"
            ) from error
        log_file_fields(rpggeek_query=query)
        return RpggeekResult(query=query, results=results)


def _patiently[T](
    request: str,
    call: Callable[[], Coroutine[Any, Any, T]],
    refusals: list[dict[str, Any]],
) -> T:
    """Make one request, waiting and asking again when RPGGeek refuses it.

    Every refusal is added to `refusals` and logged on the current file's events as it
    happens, so the log says exactly what was refused even when a later try succeeds.
    Raises the last refusal once `_REFUSAL_WAITS` is used up.
    """
    for wait in (*_REFUSAL_WAITS, None):
        try:
            return asyncio.run(call())
        except (RequestRefusedError, RateLimitError) as error:
            if isinstance(error, RequestRefusedError):
                said = {"status": error.status_code, **error.details}
            else:
                said = {"status": 429, "retry_after": error.retry_after}
                if wait is not None and error.retry_after:
                    wait = min(max(wait, error.retry_after), _LONGEST_WAIT)
            refusals.append({"request": request, **said, "waiting_seconds": wait})
            log_file_fields(rpggeek_refusals=refusals)
            log_file_stage("rpggeek_refused")
            if wait is None:
                raise
            warning(f"RPGGeek refused a request; retrying in {wait:.0f}s: {error}")
            time.sleep(wait)
    raise AssertionError("unreachable")


def _detail_targets(query: str, candidates: Sequence[Candidate]) -> list[int]:
    """Indexes to look up in full: the first, then exact name matches, capped."""
    if not candidates:
        return []
    wanted = comparable_name(query)
    exact = [
        index
        for index, candidate in enumerate(candidates)
        if index != 0 and comparable_name(candidate.name) == wanted
    ]
    return [0, *exact][:_DETAIL_LIMIT]
