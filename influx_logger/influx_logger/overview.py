"""Smallest and largest value of every hour, kept for series with many values.

A chart over years only needs these. Reading them again from some hundred
million values takes the database a long time, so finished months are kept in a
file. They are read again after a change by the app and once a week when used.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
import contextlib
import gzip
import hashlib
import json
import logging
import os
from pathlib import Path
import time

_LOGGER = logging.getLogger(__name__)

HOUR = 3600 * 1_000_000_000
BLOCK = 30 * 24 * HOUR
# Up to here values can still arrive late: the HA history goes back 10 days
SETTLED = 11 * 24 * HOUR
# With fewer values the database is fast enough by itself
WORTHWHILE = 5000
REFRESH_SECONDS = 7 * 86_400
UNUSED_SECONDS = 60 * 86_400
IN_MEMORY = 4

# Time, smallest value, largest value, number of values
type Bucket = tuple[int, float, float, int]
type Read = Callable[[int, int], Awaitable[list[Bucket]]]


class Overview:
    """Files with hourly extremes, one per series and field."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        for path in folder.iterdir():
            if path.stat().st_mtime < time.time() - UNUSED_SECONDS:
                path.unlink(missing_ok=True)
        # key -> {number of the block: (time it was read, buckets)}
        self._known: OrderedDict[str, dict[int, tuple[float, list[Bucket]]]] = (
            OrderedDict()
        )
        self._names: dict[str, set[str]] = {}
        self._versions: dict[str, int] = {}
        # Ranges that are being changed at the moment
        self._dirty: list[tuple[str, int, int]] = []
        self._tasks: set[asyncio.Task[None]] = set()

    def _path(self, key: str) -> Path:
        return self._folder / f"{key}.json.gz"

    @staticmethod
    def _key(source: str, measurement: str, field: str) -> str:
        # The measurement comes first, so all files of it can be found
        name = hashlib.sha256(measurement.encode()).hexdigest()[:16]
        return f"{name}-{hashlib.sha256(f'{source}\n{field}'.encode()).hexdigest()[:16]}"

    async def _open(self, key: str) -> dict[int, tuple[float, list[Bucket]]]:
        if key in self._known:
            self._known.move_to_end(key)
            return self._known[key]

        def read() -> dict[int, tuple[float, list[Bucket]]]:
            path = self._path(key)
            if not path.exists():
                return {}
            os.utime(path)
            with gzip.open(path, "rt", encoding="utf-8") as file:
                data = json.load(file)
            return {
                int(number): (at, [(row[0] * HOUR, *row[1:]) for row in rows])
                for number, (at, rows) in data.items()
            }

        found: dict[int, tuple[float, list[Bucket]]] = {}
        try:
            found = await asyncio.to_thread(read)
        except (OSError, EOFError, ValueError, TypeError) as err:
            _LOGGER.warning("Hourly values are read again: %s", err)
        # Another request may have been faster
        blocks = self._known.setdefault(key, found)
        while len(self._known) > IN_MEMORY:
            self._known.popitem(last=False)
        return blocks

    async def _save(self, key: str) -> None:
        blocks = dict(self._known.get(key, {}))

        def write() -> None:
            path = self._path(key)
            if not blocks:
                path.unlink(missing_ok=True)
                return
            temp = path.with_suffix(f".{time.time_ns()}")
            data = {
                number: (at, [(row[0] // HOUR, *row[1:]) for row in rows])
                for number, (at, rows) in blocks.items()
            }
            with gzip.open(temp, "wt", encoding="utf-8", compresslevel=3) as file:
                json.dump(data, file)
            temp.rename(path)

        try:
            await asyncio.to_thread(write)
        except OSError as err:
            # Only slower the next time
            _LOGGER.warning("Hourly values could not be kept: %s", err)

    async def hours(
        self, source: str, measurement: str, field: str, span: tuple[int, int], read: Read
    ) -> list[Bucket]:
        """Buckets of whole hours. read gets them from the database."""
        start, end = span
        key = self._key(source, measurement, field)
        blocks = await self._open(key)
        version = self._versions.get(measurement, 0)
        settled = (time.time_ns() - SETTLED) // BLOCK
        numbers = range(start // BLOCK, (end - 1) // BLOCK + 1)
        result: list[Bucket] = []
        missing: list[int] = []
        old: list[int] = []
        for number in numbers:
            if number in blocks:
                at, rows = blocks[number]
                result += [row for row in rows if start <= row[0] < end]
                if time.time() - at > REFRESH_SECONDS:
                    old.append(number)
            else:
                missing.append(number)
        changed = False
        for first, last in _runs(missing):
            # Whole months where they can be kept, otherwise only what is needed
            begin = first * BLOCK if first < settled else max(start, first * BLOCK)
            until = min(end, (last + 1) * BLOCK)
            if last < settled:
                until = (last + 1) * BLOCK
            rows = await read(begin, until - 1)
            result += [row for row in rows if start <= row[0] < end]
            changed |= self._keep(key, measurement, version, (first, last), rows)
        if changed:
            await self._save(key)
        if old and measurement not in {name for name, _, _ in self._dirty}:
            task = asyncio.create_task(self._refresh(key, measurement, old, read))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        result.sort()
        return result

    def _keep(
        self,
        key: str,
        measurement: str,
        version: int,
        span: tuple[int, int],
        rows: list[Bucket],
    ) -> bool:
        """Remember complete months with many values."""
        if version != self._versions.get(measurement, 0) or any(
            name == measurement for name, _, _ in self._dirty
        ):
            # Changed while it was being read
            return False
        blocks = self._known.get(key)
        if blocks is None:
            return False
        found: dict[int, list[Bucket]] = {}
        for row in rows:
            found.setdefault(row[0] // BLOCK, []).append(row)
        settled = (time.time_ns() - SETTLED) // BLOCK
        changed = False
        for number in range(span[0], min(span[1] + 1, settled)):
            part = found.get(number, [])
            if sum(row[3] for row in part) >= WORTHWHILE:
                blocks[number] = (time.time(), part)
                changed = True
            else:
                changed |= blocks.pop(number, None) is not None
        return changed

    async def _refresh(
        self, key: str, measurement: str, numbers: list[int], read: Read
    ) -> None:
        """Somebody else can have written into the same series."""
        version = self._versions.get(measurement, 0)
        try:
            for first, last in _runs(numbers):
                rows = await read(first * BLOCK, (last + 1) * BLOCK - 1)
                if self._keep(key, measurement, version, (first, last), rows):
                    await self._save(key)
        except Exception as err:
            _LOGGER.info("Hourly values stay as they are: %s", err)

    def touch(self, measurement: str, start: int, end: int) -> None:
        """This range is about to change."""
        for name, first, last in self._dirty:
            if name == measurement and first <= start and last >= end:
                return
        self._dirty.append((measurement, start, end))
        self._forget(measurement, start, end)

    def settle(self) -> None:
        """All changes are done, what was read meanwhile is worthless."""
        dirty, self._dirty = self._dirty, []
        for change in dirty:
            self._forget(*change)

    def _forget(self, measurement: str, start: int, end: int) -> None:
        self._versions[measurement] = self._versions.get(measurement, 0) + 1
        name = hashlib.sha256(measurement.encode()).hexdigest()[:16]
        for path in self._folder.glob(f"{name}-*"):
            key = path.name.removesuffix(".json.gz")
            if (blocks := self._known.get(key)) is None:
                # Not worth reading it just to drop a part
                path.unlink(missing_ok=True)
                continue
            gone = [n for n in blocks if start // BLOCK <= n <= end // BLOCK]
            for number in gone:
                del blocks[number]
            if gone:
                # The file is written again with the next reading
                path.unlink(missing_ok=True)

    async def close(self) -> None:
        """Stop reading in the background."""
        for task in list(self._tasks):
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*self._tasks, return_exceptions=True)


def _runs(numbers: list[int]) -> list[tuple[int, int]]:
    """Neighbouring numbers as ranges."""
    result: list[tuple[int, int]] = []
    for number in sorted(numbers):
        if result and result[-1][1] == number - 1:
            result[-1] = (result[-1][0], number)
        else:
            result.append((number, number))
    return result


def merge(rows: list[Bucket], slot: int) -> list[Bucket]:
    """Fewer and longer slots."""
    found: dict[int, Bucket] = {}
    for ts, low, high, count in rows:
        at = ts // slot * slot
        if (old := found.get(at)) is not None:
            low, high, count = min(low, old[1]), max(high, old[2]), count + old[3]
        found[at] = (at, low, high, count)
    return [found[at] for at in sorted(found)]
