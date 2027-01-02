"""Hourly values for the long-term statistics of Home Assistant. No I/O.

Measured values get mean, minimum and maximum of each hour, weighted by time.
Counters get their reading and a sum that only grows by real consumption: it
goes on when the counter starts again or was replaced.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import pairwise

from .lineproto import Point
from .rules import FIELD_MAX, FIELD_MIN, FIELD_VALUE, SECOND
from .sources import plain_number

HOUR_NS = 3600 * SECOND
# A value counts until the next one, but not over a longer pause: nobody knows
# whether it was an outage
CARRY_HOURS = 3
# A counter may go back a little, Home Assistant does not take that for a reset
DIP = 0.9
# Wrong values are gone again after this time, otherwise the counter was replaced
BACK_HOURS = 72
# How much of the way has to happen at once to be a wrong value
SUDDEN = 0.9
# So many times the usual consumption is still possible after a reset
ROOM = 10
# Counters that go back more often than that run in both directions
BOTH_WAYS = 0.01

type Mean = tuple[float, float, float]
type Reading = tuple[int, float]


@dataclass(slots=True)
class _Hour:
    total: float = 0.0
    weight: int = 0
    low: float = float("inf")
    high: float = float("-inf")

    def include(self, low: float, high: float) -> None:
        self.low, self.high = min(self.low, low), max(self.high, high)


class Means:
    """Mean, minimum and maximum of each hour. Takes points oldest first."""

    def __init__(self, end: int) -> None:
        # Start of the first hour that is not wanted any more
        self._end = end
        self._last: tuple[int, float] | None = None
        self._hours: dict[int, _Hour] = {}

    def _valid(self, start: int, end: int, value: float) -> None:
        """This was the value from start to end."""
        while start < end:
            hour = start // HOUR_NS * HOUR_NS
            until = min(end, hour + HOUR_NS)
            entry = self._hours.setdefault(hour, _Hour())
            entry.total += value * (until - start)
            entry.weight += until - start
            entry.include(value, value)
            start = until

    def _close(self, ts: int) -> None:
        if self._last is None:
            return
        last, value = self._last
        if ts - last >= CARRY_HOURS * HOUR_NS:
            ts = (last // HOUR_NS + 1) * HOUR_NS
        self._valid(last, min(ts, self._end), value)

    def add(self, points: list[Point]) -> None:
        """Process points, sorted by time."""
        for point in points:
            value = plain_number(point.fields.get(FIELD_VALUE))
            if value is None or point.ts >= self._end:
                continue
            self._close(point.ts)
            self._last = point.ts, value
            entry = self._hours.setdefault(point.ts // HOUR_NS * HOUR_NS, _Hour())
            entry.include(
                float(point.fields.get(FIELD_MIN, value)),
                float(point.fields.get(FIELD_MAX, value)),
            )

    def take(self) -> dict[int, Mean]:
        """Finish and hand over all hours."""
        self._close(self._end)
        self._last = None
        return {
            hour: (x.total / x.weight if x.weight else x.low, x.low, x.high)
            for hour, x in sorted(self._hours.items())
        }


def fill(rows: dict[int, Mean]) -> dict[int, Mean]:
    """Short pauses in hours that were calculated by the database."""
    result: dict[int, Mean] = {}
    before: int | None = None
    for hour, row in sorted(rows.items()):
        if before is not None and hour - before <= CARRY_HOURS * HOUR_NS:
            for missing in range(before + HOUR_NS, hour, HOUR_NS):
                result[missing] = (result[before][0],) * 3
        result[hour] = row
        before = hour
    return result


@dataclass(frozen=True, slots=True)
class Doubt:
    """Readings that look wrong: first one, and the first one after them."""

    first: int
    after: int


@dataclass(frozen=True, slots=True)
class Notice:
    """Something special on the way, before and after it."""

    ts: int
    before: float
    after: float


@dataclass(slots=True)
class Joined:
    """Sum of a counter, hour by hour, beginning with 0."""

    sums: list[float]
    # Started again or replaced
    resets: list[Notice] = field(default_factory=list)
    # Grew faster than allowed, not counted
    jumps: list[Notice] = field(default_factory=list)
    # Most consumption in one hour that was counted
    largest: Notice | None = None
    usual: float = 0.0


def _steps(readings: list[Reading]) -> list[float]:
    """Consumption per hour, without the steps back."""
    return sorted(
        (b - a) / max(1, (t - s) / HOUR_NS)
        for (s, a), (t, b) in pairwise(readings)
        if b > a
    )


def usual(readings: list[Reading]) -> float:
    """What is normal in an hour with much consumption."""
    steps = _steps(readings)
    return steps[int(0.99 * (len(steps) - 1))] if steps else 0.0


def both_ways(readings: list[Reading]) -> bool:
    """Does it go back all the time, like a meter for the balance?"""
    values = [value for _, value in readings]
    back = sum(DIP * a <= b < a if a > 0 else b < a for a, b in pairwise(values))
    return back > max(3, BOTH_WAYS * len(readings))


def doubts(readings: list[Reading]) -> list[Doubt]:
    """Drops to 0 and peaks that are over soon.

    A meter per day also goes back to 0. The difference is that it climbs slowly,
    so what was found here has to be looked at in detail.
    """
    normal = usual(readings)
    found: list[Doubt] = []

    def near(i: int, j: int) -> bool:
        """Is the second one where the counter should be?"""
        (s, a), (t, b) = readings[i], readings[j]
        room = max(0.01 * a, normal * (t - s) / HOUR_NS)
        return 0 <= b - a <= room

    free = 0
    i = 1
    while i < len(readings):
        ts, value = readings[i]
        last = readings[i - 1][1]
        if value >= DIP * last:
            i += 1
            continue
        # Does it come back to the old course?
        j, lowest = i + 1, value
        while (
            j < len(readings)
            and readings[j][0] - ts <= BACK_HOURS * HOUR_NS
            and readings[j][1] < last
        ):
            lowest = min(lowest, readings[j][1])
            j += 1
        if (
            j < len(readings)
            and near(i - 1, j)
            and readings[j][1] - readings[j - 1][1] >= SUDDEN * (last - lowest)
        ):
            found.append(Doubt(i, j))
            free = i = j
            i += 1
            continue
        # Or was the time before too high?
        k, highest = i - 1, last
        while (
            k > free
            and ts - readings[k][0] <= BACK_HOURS * HOUR_NS
            and readings[k][1] > value
        ):
            highest = max(highest, readings[k][1])
            k -= 1
        if (
            k < i - 1
            and near(k, i)
            and readings[k + 1][1] - readings[k][1] >= SUDDEN * (highest - readings[k][1])
        ):
            found.append(Doubt(k + 1, i))
        free = i
        i += 1
    return found


def without(readings: list[Reading], wrong: list[Doubt]) -> list[Reading]:
    """Leave out wrong readings."""
    gone = {i for doubt in wrong for i in range(doubt.first, doubt.after)}
    return [x for i, x in enumerate(readings) if i not in gone]


def join(readings: list[Reading], limit: float | None, both: bool) -> Joined:
    """Add up the consumption. limit: most that is possible in an hour."""
    normal = usual(readings)
    result = Joined([0.0] if readings else [], usual=normal)
    total = most = 0.0
    for (s, a), (t, b) in pairwise(readings):
        hours = max(1.0, (t - s) / HOUR_NS)
        room = (ROOM * normal if limit is None else limit) * hours
        step = b - a
        if both:
            if limit is not None and abs(step) > room:
                result.jumps.append(Notice(t, a, b))
                step = 0.0
        elif step >= 0:
            if limit is not None and step > room:
                result.jumps.append(Notice(t, a, b))
                step = 0.0
        elif b >= DIP * a and -step <= room:
            # Goes back a little and will soon be there again
            pass
        else:
            result.resets.append(Notice(t, a, b))
            # A counter that starts at 0 has already counted this
            step = b if 0 <= b <= room else 0.0
        if step / hours > most:
            most = step / hours
            result.largest = Notice(t, a, b)
        total += step
        result.sums.append(total)
    return result
