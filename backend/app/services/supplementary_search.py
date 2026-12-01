"""Share exact supplementary provider requests within one analysis execution."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import Future, wait
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock

from backend.app.services.retrieval_models import SearchResult
from backend.app.services.run_control import check_run_control

_MAX_SEARCHES = 128
_Batch = tuple[tuple[SearchResult, ...], str | None]


@dataclass
class _SearchEntry:
    # Keep identity keys alive even if a caller replaces its provider or settings.
    provider: object
    settings: object
    result: Future[_Batch | None] = field(default_factory=Future)


class SupplementarySearches:
    def __init__(self) -> None:
        self._lock = Lock()
        self._entries: dict[tuple[int, int, str, int], _SearchEntry] = {}

    def fetch(
        self, provider: object, query: str, limit: int, search: Callable[[], _Batch],
    ) -> tuple[_Batch, bool]:
        settings = getattr(provider, "settings", None)
        key = (id(provider), id(settings), query, limit)
        while True:
            check_run_control()
            with self._lock:
                entry = self._entries.get(key)
                if entry is None:
                    pending = None
                    if len(self._entries) < _MAX_SEARCHES:
                        self._entries[key] = entry = _SearchEntry(provider, settings)
                        pending = entry.result
                    break

            while not entry.result.done():
                check_run_control()
                wait((entry.result,), timeout=0.1)
            result = entry.result.result()
            check_run_control()
            if result is not None:
                return result, True
            # An empty or failed attempt leaves this caller able to search again.

        reusable = None
        try:
            result = search()
            check_run_control()
            if result[0]:
                reusable = result
            return result, False
        except BaseException as exc:
            if pending is not None and not isinstance(exc, Exception):
                pending.set_exception(exc)
            raise
        finally:
            if pending is not None:
                if reusable is None:
                    with self._lock:
                        del self._entries[key]
                if not pending.done():
                    pending.set_result(reusable)


_active_searches: ContextVar[SupplementarySearches | None] = ContextVar("supplementary_searches", default=None)


@contextmanager
def supplementary_search_scope(*, enabled: bool) -> Iterator[None]:
    token = _active_searches.set(SupplementarySearches() if enabled else None)
    try:
        yield
    finally:
        _active_searches.reset(token)


def get_supplementary_searches() -> SupplementarySearches | None:
    return _active_searches.get()
