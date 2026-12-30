"""Saved copies of points that were deleted or corrected, for undo."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import gzip
import json
import logging
from pathlib import Path
import time
from typing import Any

from .lineproto import Point

_LOGGER = logging.getLogger(__name__)

KEEP_DAYS = 30


@dataclass(slots=True)
class Entry:
    """One intervention."""

    id: str
    measurement: str
    action: str  # "delete", "correct" or "numbers"
    at: float
    count: int
    start: int
    end: int


def _dump(point: Point) -> str:
    return json.dumps(
        [point.tags, point.fields, point.ts, sorted(point.int_fields)],
        ensure_ascii=False,
    )


class JournalWriter:
    """Collects the points of one intervention before the database is changed."""

    def __init__(self, journal: Journal, measurement: str, action: str) -> None:
        self._journal = journal
        self._entry = Entry(
            f"{time.time_ns()}", measurement, action, time.time(), 0, 0, 0
        )
        self._path = journal.folder / f"{self._entry.id}.points.gz"
        self._file = gzip.open(self._path, "wt", encoding="utf-8", compresslevel=3)  # noqa: SIM115

    def add(self, points: list[Point]) -> None:
        """Save points."""
        entry = self._entry
        for point in points:
            self._file.write(_dump(point) + "\n")
            entry.start = min(entry.start or point.ts, point.ts)
            entry.end = max(entry.end, point.ts)
        entry.count += len(points)

    def commit(self, count: int | None = None) -> Entry:
        """Finish the copy. Only now may the database be changed.

        count: what to show if not every saved point is concerned.
        """
        self._file.close()
        if count is not None:
            self._entry.count = count
        self._journal.register(self._entry)
        return self._entry

    def abort(self) -> None:
        """Nothing was changed, drop the copy."""
        self._file.close()
        self._path.unlink(missing_ok=True)


class Journal:
    """Interventions of the last 30 days."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        self._entries: dict[str, Entry] = {}
        for path in folder.glob("*.json"):
            try:
                entry = Entry(**json.loads(path.read_text("utf-8")))
            except (OSError, ValueError, TypeError) as err:
                _LOGGER.error("Undo file %s is damaged: %s", path.name, err)
                continue
            self._entries[entry.id] = entry
        for path in folder.glob("*.points.gz"):
            if path.name.split(".")[0] not in self._entries:
                path.unlink(missing_ok=True)
        self.purge()

    def purge(self) -> None:
        """Forget old interventions."""
        limit = time.time() - KEEP_DAYS * 86400
        for entry in [e for e in self._entries.values() if e.at < limit]:
            self.remove(entry.id)

    def begin(self, measurement: str, action: str) -> JournalWriter:
        """Start a new intervention."""
        return JournalWriter(self, measurement, action)

    def register(self, entry: Entry) -> None:
        """Remember a finished copy."""
        path = self.folder / f"{entry.id}.json"
        path.write_text(json.dumps(asdict(entry), ensure_ascii=False), "utf-8")
        self._entries[entry.id] = entry

    def get(self, entry_id: str) -> Entry | None:
        """Look up an intervention."""
        return self._entries.get(entry_id)

    def list(self, measurement: str) -> list[dict[str, Any]]:
        """Interventions of a measurement, newest first."""
        found = [e for e in self._entries.values() if e.measurement == measurement]
        found.sort(key=lambda entry: entry.at, reverse=True)
        return [asdict(e) | {"start": str(e.start), "end": str(e.end)} for e in found]

    def points(self, entry: Entry) -> list[Point]:
        """Saved points."""
        with gzip.open(
            self.folder / f"{entry.id}.points.gz", "rt", encoding="utf-8"
        ) as file:
            return [
                Point(entry.measurement, tags, values, ts, frozenset(integers))
                for tags, values, ts, integers in map(json.loads, file)
            ]

    def touched(self, measurement: str, start: int) -> set[int]:
        """Times the user has edited, they must not be filled in again."""
        times: set[int] = set()
        for entry in self._entries.values():
            if entry.measurement == measurement and entry.end >= start:
                times.update(point.ts for point in self.points(entry))
        return times

    def remove(self, entry_id: str) -> None:
        """Delete an intervention."""
        self._entries.pop(entry_id, None)
        (self.folder / f"{entry_id}.json").unlink(missing_ok=True)
        (self.folder / f"{entry_id}.points.gz").unlink(missing_ok=True)
