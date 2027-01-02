"""Saved copies of points that were deleted or corrected, for undo."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
import gzip
import json
import logging
import os
from pathlib import Path
import time
from typing import Any

from .lineproto import Point

_LOGGER = logging.getLogger(__name__)

KEEP_DAYS = 30
BATCH = 5000
# Whole ranges are replaced, undoing means: put the saved range back
RANGE_ACTIONS = ("condense", "import", "change", "drop", "map", "fill", "steps")
# Written into the statistics of Home Assistant, nothing in InfluxDB changes
EXPORT = "export"
RUNNING = "running"
INTERRUPTED = "interrupted"


@dataclass(slots=True)
class Entry:
    """One intervention."""

    id: str
    measurement: str
    action: str  # "delete", "correct", "numbers", EXPORT or one of RANGE_ACTIONS
    at: float
    count: int
    start: int
    end: int
    # Ranges that were emptied before new points were written
    ranges: list[list[int]] = field(default_factory=list)
    # Value of the tag "source" of all added points
    tag: str = ""
    # Several measurements of the same job
    group: str = ""
    # Short text for the log
    note: str = ""
    state: str = ""
    # What the statistics of Home Assistant need for undo
    statistic: dict[str, Any] = field(default_factory=dict)

    @property
    def whole(self) -> bool:
        """Undone by restoring whole ranges."""
        return self.action in (*RANGE_ACTIONS, EXPORT)


def _dump(point: Point) -> str:
    return json.dumps(
        [point.tags, point.fields, point.ts, sorted(point.int_fields)],
        ensure_ascii=False,
    )


class JournalWriter:
    """Collects the points of one intervention before the database is changed."""

    def __init__(
        self, journal: Journal, measurement: str, action: str, **more: Any
    ) -> None:
        self._journal = journal
        self._entry = Entry(
            f"{time.time_ns()}", measurement, action, time.time(), 0, 0, 0, **more
        )
        self._path = journal.folder / f"{self._entry.id}.points.gz"
        self._file = gzip.open(self._path, "wt", encoding="utf-8", compresslevel=3)  # noqa: SIM115

    @property
    def entry(self) -> Entry:
        """What the log will show."""
        return self._entry

    def span(self, start: int, end: int) -> None:
        """Range of added points, they are not part of the copy."""
        self._entry.start, self._entry.end = start, end

    def register(self) -> None:
        """From now on the entry survives a crash."""
        self._entry.state = RUNNING
        self._journal.register(self._entry)

    def add(self, points: list[Point]) -> None:
        """Save points."""
        entry = self._entry
        for point in points:
            self._file.write(_dump(point) + "\n")
            entry.start = min(entry.start or point.ts, point.ts)
            entry.end = max(entry.end, point.ts)
        entry.count += len(points)

    def mark(self) -> None:
        """Remember this place, for the case that the following is not needed."""
        self._file.close()
        entry = self._entry
        self._mark = (self._path.stat().st_size, entry.start, entry.end, entry.count)
        self._reopen()

    def rollback(self) -> None:
        """Forget what was added since the mark."""
        self._file.close()
        size, self._entry.start, self._entry.end, self._entry.count = self._mark
        os.truncate(self._path, size)
        self._reopen()

    def _reopen(self) -> None:
        self._file = gzip.open(self._path, "at", encoding="utf-8", compresslevel=3)  # noqa: SIM115

    def secure(self, start: int, end: int, joined: bool = False) -> Entry:
        """Save what was added so far. Afterwards this range may be emptied.

        The copy stays open for further ranges, the entry survives a crash.
        joined: nothing was left out since the range before.
        """
        self._file.flush()
        with open(self._path, "rb") as file:
            os.fsync(file.fileno())
        if joined and self._entry.ranges:
            self._entry.ranges[-1][1] = end
        else:
            self._entry.ranges.append([start, end])
        self.register()
        return self._entry

    def commit(self, count: int | None = None) -> Entry:
        """Finish the copy. Only now may the database be changed.

        count: what to show if not every saved point is concerned.
        """
        self._file.close()
        if count is not None:
            self._entry.count = count
        self._entry.state = ""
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
            if entry.state == RUNNING:
                entry.state = INTERRUPTED
        for path in folder.glob("*.points.gz"):
            if path.name.split(".")[0] not in self._entries:
                path.unlink(missing_ok=True)
        self.purge()

    def purge(self) -> None:
        """Forget old interventions."""
        limit = time.time() - KEEP_DAYS * 86400
        for entry in [e for e in self._entries.values() if e.at < limit]:
            self.remove(entry.id)

    def begin(self, measurement: str, action: str, **more: Any) -> JournalWriter:
        """Start a new intervention."""
        return JournalWriter(self, measurement, action, **more)

    def register(self, entry: Entry) -> None:
        """Remember a finished copy."""
        path = self.folder / f"{entry.id}.json"
        path.write_text(json.dumps(asdict(entry), ensure_ascii=False), "utf-8")
        self._entries[entry.id] = entry

    def mark_interrupted(self, entry: Entry) -> None:
        """The job did not come to its end."""
        entry.state = INTERRUPTED
        self.register(entry)

    def get(self, entry_id: str) -> Entry | None:
        """Look up an intervention."""
        return self._entries.get(entry_id)

    def list(self, measurement: str) -> list[dict[str, Any]]:
        """Interventions of a measurement, newest first."""
        found = [e for e in self._entries.values() if e.measurement == measurement]
        return self._shown(found)

    @staticmethod
    def _shown(entries: list[Entry]) -> list[dict[str, Any]]:
        entries.sort(key=lambda entry: (entry.at, entry.id), reverse=True)
        return [
            asdict(e)
            | {"start": str(e.start), "end": str(e.end), "ranges": len(e.ranges)}
            for e in entries
        ]

    def everything(self) -> list[dict[str, Any]]:
        """All interventions, newest first."""
        return self._shown(list(self._entries.values()))

    def related(self, entry_id: str) -> list[Entry]:
        """An entry and all others of the same job, newest first."""
        if (entry := self.get(entry_id)) is None:
            return []
        if not entry.group:
            return [entry]
        found = [e for e in self._entries.values() if e.group == entry.group]
        return sorted(found, key=lambda e: e.id, reverse=True)

    def blocked_by(self, entry: Entry) -> Entry | None:
        """A later intervention in the same range that has to be undone first."""
        for other in self._entries.values():
            if (other.action == EXPORT) != (entry.action == EXPORT):
                # They are in different databases
                continue
            if other.measurement != entry.measurement or other.id <= entry.id:
                continue
            if entry.action == EXPORT or (
                (other.whole or entry.whole)
                and other.start <= entry.end
                and other.end >= entry.start
            ):
                return other
        return None

    def points(self, entry: Entry) -> list[Point]:
        """Saved points."""
        return [point for batch in self.batches(entry) for point in batch]

    def batches(self, entry: Entry) -> Iterator[list[Point]]:
        """Saved points in portions, a copy can be larger than the memory."""
        batch: list[Point] = []
        try:
            with gzip.open(
                self.folder / f"{entry.id}.points.gz", "rt", encoding="utf-8"
            ) as file:
                for line in file:
                    tags, values, ts, integers = json.loads(line)
                    batch.append(
                        Point(entry.measurement, tags, values, ts, frozenset(integers))
                    )
                    if len(batch) >= BATCH:
                        yield batch
                        batch = []
        except (EOFError, ValueError):
            # Cut off by a crash. Everything before that is complete, and nothing
            # was deleted that had not been saved to the disk before.
            if entry.state != INTERRUPTED:
                raise
        if batch:
            yield batch

    def touched(self, measurement: str, start: int) -> set[int]:
        """Times the user has edited, they must not be filled in again."""
        times: set[int] = set()
        for entry in self._entries.values():
            if (
                entry.measurement == measurement
                and entry.end >= start
                and (not entry.whole or entry.action == "change")
            ):
                for batch in self.batches(entry):
                    times.update(point.ts for point in batch if point.ts >= start)
        return times

    def remove(self, entry_id: str) -> None:
        """Delete an intervention."""
        self._entries.pop(entry_id, None)
        (self.folder / f"{entry_id}.json").unlink(missing_ok=True)
        (self.folder / f"{entry_id}.points.gz").unlink(missing_ok=True)
