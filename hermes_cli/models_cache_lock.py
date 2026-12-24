"""Cross-process lock for ``provider_models_cache.json`` read-modify-write.

Parallel prefetch workers, SWR refresh threads and other Hermes processes (dashboard, desktop,
CLI) all rewrite the one cache file; each write must re-read it under this lock or a slow writer
puts back the snapshot it loaded before its fetch, dropping rows written meanwhile.

Also the listing scope: one picker listing reads the file once, not once per provider.
"""

import contextvars
import logging
import threading
from collections import deque
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

_thread_lock = threading.Lock()
_holder = threading.local()


@contextmanager
def provider_models_cache_lock(path: Path):
    from hermes_cli.auth import _file_lock
    with _thread_lock, _file_lock(path.with_name(path.name + ".lock"), _holder, 10.0,
                                  f"Timed out waiting for the provider models cache lock ({path})"):
        yield


def write_under_cache_lock(path: Path, write: Callable[[], None]) -> None:
    """Run ``write`` (re-read, set one row, save) under the thread + cross-process lock.

    The file is a cache: an unwritable home or a wedged lock skips the write instead of failing
    the model listing that triggered it."""
    try:
        with provider_models_cache_lock(path):
            write()
    except (OSError, TimeoutError):
        logger.debug("provider models cache write skipped (%s)", path, exc_info=True)


# Threads that run one listing's background refreshes. Each saves its rows once, so a listing with N
# stale providers rewrites the cache file at most this many times, not N.
_REFRESH_WORKERS = 8


class _Listing:
    """One listing's copy of the cache file, and the refreshes it asked for."""

    def __init__(self) -> None:
        self.owner = threading.get_ident()
        self.cache: Optional[dict] = None
        self.refreshes: deque = deque()  # (cache key, fetch -> entry or None, done)


_listing: contextvars.ContextVar[Optional[_Listing]] = contextvars.ContextVar(
    "provider_models_listing", default=None)


def _active_listing() -> Optional[_Listing]:
    # A thread started with a copied context reads the live file and runs its own refreshes.
    listing = _listing.get()
    return listing if listing is not None and listing.owner == threading.get_ident() else None


@contextmanager
def provider_models_listing():
    """Build one listing. Its rows share one read of the cache file (a read parses every row, so one per
    provider is quadratic), and its background refreshes start once the rows are built, so they do not
    compete with the reply for the interpreter."""
    if _active_listing() is not None:
        yield
        return
    listing = _Listing()
    token = _listing.set(listing)
    try:
        yield
    finally:
        _listing.reset(token)
        _start_refreshes(listing.refreshes)


def listing_cache(load: Callable[[], dict]) -> dict:
    """The active listing's copy of the cache, else a fresh ``load()``. Read-only: writers re-read."""
    listing = _active_listing()
    if listing is None:
        return load()
    if listing.cache is None:
        listing.cache = load()
    return listing.cache


def start_refresh(cache_key: str, fetch: Callable[[], Optional[dict]], done: Callable[[], None]) -> None:
    """Refresh one row off-thread: with the active listing's others once its rows are built, else now.
    ``fetch`` returns the fresh entry or None; ``done`` always runs."""
    listing = _active_listing()
    if listing is not None:
        listing.refreshes.append((cache_key, fetch, done))
    else:
        _start_refreshes(deque([(cache_key, fetch, done)]))


def store_entries(entries: dict[str, dict]) -> None:
    """Write rows into the disk cache in ONE save, re-reading it under the thread + cross-process locks:
    a slow fetch worker or another process must never write back the snapshot it loaded before fetching.
    A curated ``fallback`` row never replaces a live row for the same credentials that landed meanwhile."""
    from hermes_cli import models

    def write_rows() -> None:
        cache = models._load_provider_models_cache()
        kept = {key: entry for key, entry in entries.items() if not (
            entry.get("fallback") and models._cache_entry_valid(cache.get(key), entry["fp"])
            and not cache[key].get("fallback"))}
        if kept:
            cache.update(kept)
            models._save_provider_models_cache(cache)

    write_under_cache_lock(models._provider_models_cache_path(), write_rows)


def _start_refreshes(refreshes: deque) -> None:
    def run() -> None:
        entries: dict[str, dict] = {}
        finished: list[Callable[[], None]] = []
        try:
            while True:
                try:
                    cache_key, fetch, done = refreshes.popleft()  # shared: a hung probe holds one worker
                except IndexError:
                    break
                finished.append(done)
                try:
                    if entry := fetch():
                        entries[cache_key] = entry
                except Exception:
                    logger.debug("SWR refresh failed for %s", cache_key, exc_info=True)
            if entries:  # on the fetching thread: a cache plugin may stamp rows per thread
                store_entries(entries)
        except Exception:
            logger.debug("provider models refresh failed", exc_info=True)
        finally:
            for done in finished:
                done()

    for cache_key, _, _ in list(refreshes)[:_REFRESH_WORKERS]:
        # copy_context: the refresh must read the calling profile's credentials and write ITS disk cache.
        threading.Thread(target=partial(contextvars.copy_context().run, run), daemon=True,
                         name=f"model-cache-swr-{cache_key}").start()
