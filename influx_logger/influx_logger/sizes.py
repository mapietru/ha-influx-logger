"""How much space each measurement needs, estimated from the stored values.

InfluxDB 1.x only knows the size of a whole database. Every stored value has its
own timestamp, so the number of values per field is a good measure. It is scaled
to the real size of the database.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
import time
from typing import Any

from .influx_v1 import InfluxError, InfluxV1

# After this time all measurements are counted again
OUTDATED = 86_400
# Pause after an error
RETRY = 600
# Bytes per value incl. timestamp, measured with typical series. Only the relation
# between them matters.
WEIGHTS = {"float": 9, "integer": 9, "string": 5, "boolean": 4}
# Number of a text or a switch, it takes only few different values
WEIGHT_PAIR = 5


def weight(counts: dict[str, int], types: dict[str, str]) -> int:
    """Relative size of a measurement."""
    total = 0
    for name, count in counts.items():
        size = WEIGHTS.get(types.get(name, "float"), 9)
        if name == "value" and types.get("state") == "string":
            size = WEIGHT_PAIR
        total += count * size
    return total


class Sizes:
    """Counts all measurements from time to time and remembers the result."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._database: list[str] = []
        self._at = 0.0
        # Name: {points, fields, weight}
        self._found: dict[str, dict[str, int]] = {}
        self.running = False
        self.done = self.total = 0
        self.error = ""
        self._failed = 0.0
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
            data = json.loads(path.read_text("utf-8"))
            self._database, self._at = data["database"], data["at"]
            self._found = data["found"]

    @staticmethod
    def _key(influx: InfluxV1) -> list[str]:
        return [influx.connection.url, influx.connection.database]

    def outdated(self, influx: InfluxV1) -> bool:
        """Is there something to count?"""
        return time.time() - self._failed > RETRY and (
            self._database != self._key(influx)
            or time.time() - self._at > OUTDATED
            or bool(influx.changed)
        )

    async def count(self, influx: InfluxV1, everything: bool = False) -> None:
        """Count one measurement after the other, with pauses for the recording."""
        if self.running:
            return
        self.running, self.error = True, ""
        key = self._key(influx)
        try:
            everything |= self._database != key or time.time() - self._at > OUTDATED
            changed = set(influx.changed)
            influx.changed -= changed
            old = {} if everything else self._found
            names = await influx.measurements()
            types = await influx.all_fields()
            found = {name: old[name] for name in names if name in old}
            missing = [name for name in names if name not in old or name in changed]
            self.done, self.total = 0, len(missing)
            for name in missing:
                begin = time.monotonic()
                counts = await influx.counts(name)
                found[name] = {
                    "points": max(counts.values(), default=0),
                    "fields": len(counts),
                    "weight": weight(counts, types.get(name, {})),
                }
                self.done += 1
                await asyncio.sleep(min(5, time.monotonic() - begin))
            self._database, self._found = key, found
            if everything:
                self._at = time.time()
            self._path.write_text(
                json.dumps({"database": key, "at": self._at, "found": found}), "utf-8"
            )
        except InfluxError as err:
            self.error, self._failed = str(err), time.time()
        finally:
            self.running = False

    def list(self, influx: InfluxV1, size: int | None) -> list[dict[str, Any]]:
        """Measurements of the present database, the largest first."""
        if self._database != self._key(influx):
            return []
        total = sum(x["weight"] for x in self._found.values())
        return [
            {
                "name": name,
                "points": x["points"],
                "fields": x["fields"],
                "share": x["weight"] / total if total else 0,
                "size": round(size * x["weight"] / total) if size and total else None,
            }
            for name, x in sorted(
                self._found.items(), key=lambda item: -item[1]["weight"]
            )
            if x["points"]
        ]

    @property
    def at(self) -> float:
        """When everything was counted."""
        return self._at
