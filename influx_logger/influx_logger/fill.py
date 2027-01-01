"""Fields that are missing in stored points, taken from another source. No I/O."""

from __future__ import annotations

from collections import deque
from collections.abc import AsyncIterator
from typing import Any

from .lineproto import Point
from .rules import FIELD_BOOL, FIELD_STATE, FIELD_VALUE
from .sources import Fields, Row

MAIN = (FIELD_VALUE, FIELD_BOOL, FIELD_STATE)
# Times from the HA history can differ by a microsecond. It has to stay below the
# millisecond between the two points of a step.
TOLERANCE_NS = 1500


def field_names(attributes: tuple[str, ...] | str) -> set[str] | None:
    """Fields that can come from the recorded attributes, None means all."""
    if attributes == "all":
        return None
    return {f"{name}{end}" for name in attributes for end in ("", "_str", "_", "__str")}


class Filler:
    """Adds to each point what was true at its time. What exists is never changed.

    Every row of the source tells all attributes. One that is missing there did not
    exist at that time, so an older value is not carried on.
    """

    def __init__(
        self,
        rows: AsyncIterator[list[Row]],
        names: set[str] | None,
        types: dict[str, str],
    ) -> None:
        self._rows = rows
        self._names = names
        self._types = types
        self._waiting: deque[Row] = deque()
        self._over = False
        self._current: Fields = {}
        # Number of added values per field, and the last one as an example
        self.added: dict[str, int] = {}
        self.examples: Fields = {}

    async def load(self, until: int) -> None:
        """Read the source up to a time."""
        until += TOLERANCE_NS
        while not self._over and (not self._waiting or self._waiting[-1][0] <= until):
            rows = await anext(self._rows, None)
            if rows is None:
                self._over = True
            else:
                self._waiting.extend(rows)

    def _wanted(self, name: str) -> bool:
        if name in MAIN or name.startswith("logger_"):
            return False
        return self._names is None or name in self._names

    def _fitting(self, name: str, value: Any) -> Any:
        """Value in the type of the target, None if it does not fit."""
        text, switch = isinstance(value, str), isinstance(value, bool)
        match self._types.get(name):
            case "string":
                return value if text else None
            case "boolean":
                return value if switch else None
            case "integer":
                return int(value) if not text and value == int(value) else None
        if text and name not in self._types:
            return value
        return None if text else float(value)

    def change(self, point: Point) -> Point | None:
        """The point with its missing fields, None if nothing is added."""
        while self._waiting and self._waiting[0][0] <= point.ts + TOLERANCE_NS:
            self._current = self._waiting.popleft()[1]
        if point.fields.keys().isdisjoint(MAIN):
            return None
        new = {
            name: fitting
            for name, value in self._current.items()
            if name not in point.fields
            and self._wanted(name)
            and (fitting := self._fitting(name, value)) is not None
        }
        if not new:
            return None
        for name, value in new.items():
            self.added[name] = self.added.get(name, 0) + 1
            self.examples[name] = value
        integers = {name for name in new if self._types.get(name) == "integer"}
        return Point(
            point.measurement,
            point.tags,
            point.fields | new,
            point.ts,
            point.int_fields | integers,
        )
