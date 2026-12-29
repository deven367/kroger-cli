"""Small JSON file cache (replaces the old pickle cache).

Entries are keyed by ``(domain, account_key, func_name)`` and each carries its
own ``expire`` timestamp, checked on every read. Writes reload the file under a
lock, merge, and atomically replace it, so concurrent processes don't clobber
each other's entries.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import time
from pathlib import Path
from typing import Any, Callable

from kroger_cli import config as cfg

try:  # POSIX only; on other platforms we rely on the atomic replace alone.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

DEFAULT_TTL_SECONDS = 3600
CACHE_VERSION = 1
MISSING = object()


class JsonCache:
    def __init__(self, path: Path | None = None, clock: Callable[[], float] = time.time):
        self.path = Path(path) if path is not None else cfg.cache_file()
        self.clock = clock

    @staticmethod
    def _key(key: tuple) -> str:
        return json.dumps([str(part) for part in key])

    def _load(self) -> dict[str, Any]:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
            return {}
        entries = data.get("entries")
        return entries if isinstance(entries, dict) else {}

    @contextlib.contextmanager
    def _locked(self):
        cfg.ensure_private_dir(self.path.parent)
        if fcntl is None:
            yield
            return
        lock_path = self.path.with_name(self.path.name + ".lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, cfg.FILE_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _write(self, entries: dict[str, Any]) -> None:
        now = self.clock()
        live = {k: v for k, v in entries.items() if isinstance(v, dict) and v.get("expire", 0) > now}
        payload = json.dumps({"version": CACHE_VERSION, "entries": live}, separators=(",", ":"))
        cfg.write_private_file(self.path, payload)

    def get(self, key: tuple) -> Any:
        entry = self._load().get(self._key(key))
        if not isinstance(entry, dict) or entry.get("expire", 0) <= self.clock():
            return MISSING
        return entry.get("data")

    def set(self, key: tuple, value: Any, ttl: float = DEFAULT_TTL_SECONDS) -> None:
        json.dumps(value)  # fail loudly before touching the file if not serialisable
        with self._locked():
            entries = self._load()
            entries[self._key(key)] = {"expire": self.clock() + ttl, "data": value}
            self._write(entries)

    def delete(self, key: tuple) -> bool:
        """Drop one entry; return whether it existed."""
        with self._locked():
            entries = self._load()
            existed = entries.pop(self._key(key), None) is not None
            if existed:
                self._write(entries)
        return existed

    def clear(self, domain: str | None = None) -> int:
        """Drop every entry (or only those for ``domain``); return how many."""
        with self._locked():
            entries = self._load()
            if domain is None:
                removed = len(entries)
                entries = {}
            else:
                keep = {}
                for k, v in entries.items():
                    try:
                        parts = json.loads(k)
                    except ValueError:
                        continue
                    if not (isinstance(parts, list) and parts and parts[0] == domain):
                        keep[k] = v
                removed = len(entries) - len(keep)
                entries = keep
            self._write(entries)
        return removed


def memoized(func=None, *, ttl: float = DEFAULT_TTL_SECONDS):
    """Cache a method's non-``None`` JSON-serialisable return value.

    The owning object must provide ``cache`` (a :class:`JsonCache`),
    ``cache_key()`` returning ``(domain, account_key)``, and ``no_cache``.
    With ``no_cache`` set the cache is neither read nor written.
    """

    def decorator(f):
        @functools.wraps(f)
        def wrapper(self, *args):
            if getattr(self, "no_cache", False):
                return f(self, *args)
            key = (*self.cache_key(), f.__name__, *args)
            hit = self.cache.get(key)
            if hit is not MISSING:
                return hit
            value = f(self, *args)
            if value is not None:
                self.cache.set(key, value, ttl)
            return value

        return wrapper

    return decorator(func) if func is not None else decorator
