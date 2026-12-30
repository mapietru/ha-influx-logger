"""Condensing of old values. Pure logic without I/O.

Several points of a time slot become one. A value counts as long as it was
valid, not by the number of points: a sensor that writes only changes would
otherwise get a wrong mean.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .lineproto import Point
from .rules import FIELD_BOOL, FIELD_MAX, FIELD_MIN, FIELD_STATE, FIELD_VALUE, SECOND

SLOTS = (60, 300, 900, 3600)
# Older values are not carried into a slot, in between there may be an outage
CARRY_NS = 3600 * SECOND
_DROPPED = ("logger_repeated", "logger_corrected", "logger_changed_by", "repeated")

type _Key = tuple[tuple[str, str], ...]


@dataclass(slots=True)
class _Sum:
    """Mean of one field, weighted by time."""

    ts: int
    value: float
    total: float = 0.0
    weight: int = 0

    def until(self, ts: int) -> None:
        self.total += self.value * (ts - self.ts)
        self.weight += ts - self.ts
        self.ts = ts

    def mean(self, end: int) -> float:
        self.until(end)
        return self.total / self.weight if self.weight else self.value


@dataclass(slots=True)
class _Slot:
    start: int
    points: int = 0
    first: Point | None = None
    last: Point | None = None
    sums: dict[str, _Sum] = field(default_factory=dict)
    others: dict[str, Any] = field(default_factory=dict)
    integers: frozenset[str] = frozenset()
    low: float | None = None
    high: float | None = None

    def extremes(self, low: float, high: float) -> None:
        self.low = low if self.low is None else min(self.low, low)
        self.high = high if self.high is None else max(self.high, high)


class Condenser:
    """Takes points oldest first, returns fewer of them."""

    def __init__(self, seconds: int, counter: bool = False) -> None:
        self._length = seconds * SECOND
        self._counter = counter
        self._slots: dict[_Key, _Slot] = {}
        # Last point of each series, its value is valid until the next one
        self._previous: dict[_Key, Point] = {}
        self.result: list[Point] = []
        self.before = 0

    def add(self, points: list[Point]) -> None:
        """Process points, sorted by time."""
        for point in points:
            self.before += 1
            if FIELD_VALUE not in point.fields or not {
                FIELD_STATE,
                FIELD_BOOL,
            }.isdisjoint(point.fields):
                # Texts and switches have no mean
                self.result.append(point)
                continue
            key = tuple(sorted(point.tags.items()))
            start = point.ts // self._length * self._length
            slot = self._slots.get(key)
            if slot is None or slot.start != start:
                if slot:
                    self._close(slot)
                slot = self._slots[key] = self._open(start, self._previous.get(key))
            self._include(slot, point)
            self._previous[key] = point

    def remember(self, points: list[Point]) -> None:
        """Points that stay as they are, only their values are carried on."""
        for point in points:
            if FIELD_VALUE in point.fields and FIELD_STATE not in point.fields:
                self._previous[tuple(sorted(point.tags.items()))] = point

    def take(self) -> list[Point]:
        """Finish all slots and hand over what was collected."""
        for slot in self._slots.values():
            self._close(slot)
        self._slots.clear()
        result, self.result = self.result, []
        self.before = 0
        result.sort(key=lambda point: point.ts)
        return result

    def _open(self, start: int, previous: Point | None) -> _Slot:
        slot = _Slot(start)
        if previous and start - previous.ts <= CARRY_NS:
            for name, value in previous.fields.items():
                if _measured(name, value, previous):
                    slot.sums[name] = _Sum(start, float(value))
            value = float(previous.fields[FIELD_VALUE])
            slot.extremes(value, value)
        return slot

    @staticmethod
    def _include(slot: _Slot, point: Point) -> None:
        slot.points += 1
        slot.first = slot.first or point
        slot.last = point
        slot.integers |= point.int_fields
        value = float(point.fields[FIELD_VALUE])
        slot.extremes(
            float(point.fields.get(FIELD_MIN, value)),
            float(point.fields.get(FIELD_MAX, value)),
        )
        for name, value in point.fields.items():
            if name in (FIELD_MIN, FIELD_MAX) or name in _DROPPED:
                continue
            if not _measured(name, value, point):
                slot.others[name] = value
            elif known := slot.sums.get(name):
                known.until(point.ts)
                known.value = float(value)
            else:
                slot.sums[name] = _Sum(point.ts, float(value))

    def _close(self, slot: _Slot) -> None:
        if slot.points == 1:
            self.result.append(slot.first)
            return
        last = slot.last
        if self._counter:
            # The reading at the end of the slot, so no consumption gets lost
            fields = {k: v for k, v in last.fields.items() if k not in _DROPPED}
            self.result.append(
                Point(last.measurement, last.tags, fields, last.ts, last.int_fields)
            )
            return
        end = slot.start + self._length
        fields = {
            name: float(f"{total.mean(end):.12g}") for name, total in slot.sums.items()
        }
        fields |= slot.others | {FIELD_MIN: slot.low, FIELD_MAX: slot.high}
        self.result.append(
            Point(last.measurement, last.tags, fields, slot.start, slot.integers)
        )


def _measured(name: str, value: Any, point: Point) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and name not in point.int_fields
        and not name.startswith("logger_")
    )
