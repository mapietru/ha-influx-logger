"""What was written when and by whom, and how the database grows."""

from __future__ import annotations

import contextlib
from datetime import datetime
import json
from pathlib import Path
import time
from typing import Any

HOURS = 48
DAYS = 8
SIZE_DAYS = 400


class Stats:
    """Counters, stored in one small file."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._hours: dict[str, int] = {}
        self._entities: dict[str, dict[str, int]] = {}
        self._sizes: dict[str, int] = {}
        with contextlib.suppress(OSError, ValueError, AttributeError):
            data = json.loads(path.read_text("utf-8"))
            self._hours = dict(data.get("hours", {}))
            self._entities = dict(data.get("entities", {}))
            self._sizes = dict(data.get("sizes", {}))

    def count(self, entity_id: str, values: int) -> None:
        """Values of an entity that go to the database."""
        # UTC has no missing or doubled hours
        hour = str(int(time.time()) // 3600 * 3600)
        self._hours[hour] = self._hours.get(hour, 0) + values
        day = self._entities.setdefault(time.strftime("%Y-%m-%d"), {})
        day[entity_id] = day.get(entity_id, 0) + values

    def size(self, size: int) -> None:
        """Size of the database today."""
        self._sizes[time.strftime("%Y-%m-%d")] = size

    def forget_sizes(self) -> None:
        """Another database."""
        self._sizes.clear()

    def save(self) -> None:
        """Store, old numbers are dropped."""
        limit = time.time() - HOURS * 3600
        self._hours = {k: v for k, v in self._hours.items() if int(k) >= limit}
        for data, days in ((self._entities, DAYS), (self._sizes, SIZE_DAYS)):
            for day in sorted(data)[:-days]:
                del data[day]
        content = {
            "hours": self._hours,
            "entities": self._entities,
            "sizes": self._sizes,
        }
        temp = self._path.with_suffix(".tmp")
        temp.write_text(json.dumps(content), "utf-8")
        temp.rename(self._path)

    def hours(self) -> list[tuple[int, int]]:
        """The last 24 hours, the present one included."""
        now = int(time.time()) // 3600 * 3600
        return [
            (hour * 1000, self._hours.get(str(hour), 0))
            for hour in range(now - 23 * 3600, now + 1, 3600)
        ]

    def writers(self) -> tuple[bool, list[tuple[str, int]]]:
        """Entities by values of yesterday, on the first day of today."""
        today = time.strftime("%Y-%m-%d")
        yesterday = datetime.fromtimestamp(time.time() - 86_400).strftime("%Y-%m-%d")
        before = self._entities.get(yesterday)
        chosen = before or self._entities.get(today, {})
        return bool(before), sorted(chosen.items(), key=lambda x: (-x[1], x[0]))

    def counted(self, entity_id: str) -> dict[str, int | None]:
        """Values of an entity today and yesterday, None: not counted yet."""
        today = time.strftime("%Y-%m-%d")
        yesterday = datetime.fromtimestamp(time.time() - 86_400).strftime("%Y-%m-%d")
        before = self._entities.get(yesterday)
        return {
            "today": self._entities.get(today, {}).get(entity_id, 0),
            "yesterday": None if before is None else before.get(entity_id, 0),
        }

    def sizes(self) -> dict[str, Any]:
        """Course of the size and growth per day."""
        days = sorted(self._sizes.items())
        growth = None
        recent = days[-31:]
        if len(recent) > 1:
            ends = [datetime.strptime(x[0], "%Y-%m-%d") for x in (recent[0], recent[-1])]
            growth = (recent[-1][1] - recent[0][1]) / (ends[1] - ends[0]).days
        return {"sizes": days, "growth": growth}
