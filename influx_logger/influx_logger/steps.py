"""Steps for stored states that were only written when they changed.

Stepper: pure logic, adds the old state right before each change. Outages: times
in which nothing at all was recorded, there the state is unknown.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator
from itertools import pairwise

from .influx_v1 import InfluxV1
from .lineproto import Point
from .rules import (
    FIELD_BOOL,
    FIELD_REPEATED,
    FIELD_STATE,
    FIELD_VALUE,
    MILLISECOND,
    SECOND,
)

MAIN = (FIELD_VALUE, FIELD_BOOL, FIELD_STATE)
# A number with more different values is a measured value and no state
MOST_STATES = 20
# Distances of repeated values in seconds, 0: only the steps
REPEATS = (0, 300, 600, 1800, 3600)
# Without any value for about half an hour Home Assistant was not running
SLOT = 300
EMPTY_SLOTS = 7
DAY = 86_400 * SECOND
# In each of these parts the series that writes most regularly is looked for
PARTS = 12
# From this length on an empty time is searched hour by hour
COARSE = 2 * DAY

type Gap = tuple[int, int]


class Stepper:
    """Takes points oldest first, returns what has to be added."""

    def __init__(self, seconds: int, outages: list[Gap]) -> None:
        self._interval = seconds * SECOND
        self._outages = outages
        self._starts = [start for start, _ in outages]
        self._last: Point | None = None
        self.before = 0
        self.steps = 0
        self.repeated = 0
        # Changes that get no step, because nothing was recorded before them
        self.unknown = 0
        # Times of the last steps
        self.recent: list[int] = []

    def _valid_until(self, start: int, end: int) -> int:
        """End of a state, or the beginning of an outage before."""
        at = bisect_right(self._starts, start)
        if at and self._outages[at - 1][1] > start:
            return start
        if at < len(self._starts) and self._starts[at] < end:
            return self._starts[at]
        return end

    def add(self, points: list[Point]) -> Iterator[Point]:
        """Process points, sorted by time."""
        for point in points:
            self.before += 1
            if point.fields.keys().isdisjoint(MAIN):
                continue
            last, self._last = self._last, point
            if last is None or point.ts - last.ts < 2 * MILLISECOND:
                continue
            until = self._valid_until(last.ts, point.ts)
            if self._interval:
                ts = last.ts + self._interval
                while ts < until - MILLISECOND:
                    self.repeated += 1
                    yield _again(last, ts)
                    ts += self._interval
            if not _differs(last, point):
                continue
            if until < point.ts:
                self.unknown += 1
                continue
            self.steps += 1
            self.recent = [*self.recent[-9:], point.ts]
            yield _again(last, point.ts - MILLISECOND)


def _differs(a: Point, b: Point) -> bool:
    return any(
        a.fields[name] != b.fields[name]
        for name in MAIN
        if name in a.fields and name in b.fields
    )


def _again(point: Point, ts: int) -> Point:
    """The same state at another time, without the attributes."""
    fields = {name: point.fields[name] for name in MAIN if name in point.fields}
    integers = point.int_fields & fields.keys()
    return Point(
        point.measurement, point.tags, fields | {FIELD_REPEATED: True}, ts, integers
    )


def _gaps(starts: list[int], slot: int, empty: int) -> list[Gap]:
    """Long times between occupied slots."""
    return [(a + slot, b) for a, b in pairwise(starts) if b - a > empty * slot]


async def find_outages(
    influx: InfluxV1, names: list[str], start: int, end: int
) -> list[Gap] | None:
    """Times without a value in any measurement, None if nothing writes regularly."""
    length = max(DAY, -(-(end - start) // PARTS))
    parts = [(at, min(at + length, end)) for at in range(start, end, length)]
    chosen: list[str | None] = []
    for begin, until in parts:
        found = None
        for share in (0.5, 0.1, 0.9):
            at = max(begin, min(begin + int((until - begin) * share), until - DAY))
            sample = await influx.occupied(names, at, min(at + DAY, until), SLOT)
            best = max(sample, key=lambda name: len(sample[name]), default=None)
            if best and len(sample[best]) * SLOT * SECOND >= (min(DAY, until - at)) / 2:
                found = best
                break
        chosen.append(found)
    if not any(chosen):
        return None
    starts: set[int] = set()
    usual = next(name for name in chosen if name)
    for (begin, until), name in zip(parts, chosen, strict=True):
        usual = name or usual
        rows = await influx.occupied([usual], begin, until, SLOT)
        starts.update(rows.get(usual, ()))
    result: list[Gap] = []
    for begin, until in _gaps(sorted(starts), SLOT * SECOND, EMPTY_SLOTS - 1):
        # The others may have gone on
        coarse = until - begin > COARSE
        slot, empty = (3600, 1) if coarse else (SLOT, EMPTY_SLOTS - 1)
        found = await influx.occupied(names, begin, until - 1, slot)
        # Both ends are occupied by the series itself
        size = slot * SECOND
        edges = {(begin - 1) // size * size, until // size * size}
        others = edges.union(*found.values())
        result += [
            (max(a, begin), min(b, until)) for a, b in _gaps(sorted(others), size, empty)
        ]
    return result
