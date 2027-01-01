"""Where values can be taken over from: databases, CSV files, HA statistics."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import AsyncIterator, Iterator
import csv
from datetime import UTC, datetime, tzinfo
import math
from pathlib import Path
import re
from typing import Any

from .errors import NotPossible
from .influx_v1 import InfluxV1
from .rules import (
    FIELD_BOOL,
    FIELD_MAX,
    FIELD_MIN,
    FIELD_STATE,
    FIELD_VALUE,
    SECOND,
    pair_number,
)

MAIN = (FIELD_VALUE, FIELD_BOOL, FIELD_STATE)
BATCH = 5000
CHART_SLOTS = 400
HOUR_NS = 3600 * SECOND
CSV_ROWS = 5_000_000
SAMPLE_BYTES = 200_000
SAMPLE_ROWS = 200

type Fields = dict[str, Any]
type Row = tuple[int, Fields]
type Range = tuple[int, int]


class SourceError(NotPossible):
    """The source can't be used, the text is shown to the user."""


class DatabaseSource:
    """A measurement of an InfluxDB, the own one or another."""

    def __init__(self, influx: InfluxV1, measurement: str, field: str) -> None:
        self.influx = influx
        self.measurement = measurement
        self.field = field or FIELD_VALUE
        self.names: list[str] = []
        self.types: dict[str, str] = {}

    async def open(self) -> None:
        """Check that there is something to read."""
        self.types = await self.influx.fields(self.measurement)
        if self.field == FIELD_VALUE:
            self.names = [name for name in MAIN if name in self.types]
        elif self.field in self.types:
            self.names = [self.field]
        if not self.names:
            raise SourceError("In dieser Messreihe gibt es keine passenden Werte.")

    async def extent(self) -> Range | None:
        """Times of the first and the last value."""
        return await self.influx.extent(self.measurement, self.names)

    async def before(self, ts: int) -> int:
        """Time of the last row up to a time, or the time itself."""
        found = await self.influx.neighbour(self.measurement, ts, before=True)
        return ts if found is None else found

    async def count(self, ranges: list[Range]) -> int:
        """Number of values in some ranges."""
        return sum(
            [
                await self.influx.count(self.measurement, self.names, start, end)
                for start, end in ranges
            ]
        )

    async def hourly(self, start: int, end: int) -> dict[int, float]:
        """Means per hour, for the comparison with the target."""
        if self.types.get(self.names[0]) not in ("float", "integer"):
            return {}
        return await self.influx.means(self.measurement, self.names[0], start, end, 3600)

    async def chart(self, start: int, end: int) -> list[tuple[int, Any]]:
        """Reduced to what a chart can show."""
        found = await self.influx.summary(self.measurement, self.names, start, end)
        return found["chart"]

    async def rows(self, ranges: list[Range]) -> AsyncIterator[list[Row]]:
        """All values of some ranges, oldest first."""
        for start, end in ranges:
            async for points in self.influx.iter_points(self.measurement, start, end):
                batch = []
                for point in points:
                    if self.field == FIELD_VALUE:
                        fields = dict(point.fields)
                    elif self.field in point.fields:
                        fields = {FIELD_VALUE: point.fields[self.field]}
                    else:
                        continue
                    if not fields.keys().isdisjoint(MAIN):
                        batch.append((point.ts, fields))
                if batch:
                    yield batch


class MemorySource:
    """Values that were read completely, from a file or from HA."""

    def __init__(self, rows: list[Row]) -> None:
        rows.sort(key=lambda row: row[0])
        self.data = rows
        self._times = [row[0] for row in rows]

    async def open(self) -> None:
        """Check that there is something to read."""
        if not self.data:
            raise SourceError("Hier gibt es keine passenden Werte.")

    async def extent(self) -> Range | None:
        """Times of the first and the last value."""
        return (self._times[0], self._times[-1]) if self.data else None

    def _slice(self, start: int, end: int) -> list[Row]:
        return self.data[
            bisect_left(self._times, start) : bisect_left(self._times, end + 1)
        ]

    async def before(self, ts: int) -> int:
        """Time of the last row up to a time, or the time itself."""
        at = bisect_left(self._times, ts + 1)
        found = self._times[at - 1] if at else None
        return ts if found is None else found

    async def count(self, ranges: list[Range]) -> int:
        """Number of values in some ranges."""
        return sum(
            bisect_left(self._times, end + 1) - bisect_left(self._times, start)
            for start, end in ranges
        )

    async def hourly(self, start: int, end: int) -> dict[int, float]:
        """Means per hour, for the comparison with the target."""
        found: dict[int, list[float]] = {}
        for ts, fields in self._slice(start, end):
            if (number := plain_number(fields.get(FIELD_VALUE))) is not None:
                found.setdefault(ts // HOUR_NS * HOUR_NS, []).append(number)
        return {ts: sum(values) / len(values) for ts, values in found.items()}

    async def chart(self, start: int, end: int) -> list[tuple[int, Any]]:
        """Reduced to what a chart can show."""
        rows = [
            (ts, fields.get(FIELD_VALUE, fields.get(FIELD_STATE)))
            for ts, fields in self._slice(start, end)
        ]
        if len(rows) <= 4 * CHART_SLOTS:
            return rows
        slot = max(1, (end - start) // CHART_SLOTS)
        found: dict[int, list[tuple[int, Any]]] = {}
        for row in rows:
            found.setdefault(row[0] // slot, []).append(row)
        result = []
        for part in found.values():
            numbers = [row for row in part if plain_number(row[1]) is not None]
            ends = (
                [
                    min(numbers, key=lambda row: row[1]),
                    max(numbers, key=lambda row: row[1]),
                ]
                if numbers
                else [part[0], part[-1]]
            )
            result += sorted(set(ends))
        return result

    async def rows(self, ranges: list[Range]) -> AsyncIterator[list[Row]]:
        """All values of some ranges, oldest first."""
        for start, end in ranges:
            found = self._slice(start, end)
            for i in range(0, len(found), BATCH):
                yield found[i : i + BATCH]


def plain_number(value: Any) -> float | None:
    """A number, true and false are none."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def statistics_rows(entries: list[dict[str, Any]], counter: bool) -> list[Row]:
    """Hourly values from the long-term statistics of Home Assistant."""
    rows: list[Row] = []
    for entry in entries:
        if counter:
            # The reading at the end of the hour
            if (state := plain_number(entry.get("state"))) is not None:
                rows.append((int(entry["end"]) * 1_000_000, {FIELD_VALUE: state}))
            continue
        if (mean := plain_number(entry.get("mean"))) is None:
            continue
        fields: Fields = {FIELD_VALUE: mean}
        low, high = plain_number(entry.get("min")), plain_number(entry.get("max"))
        if low is not None and high is not None:
            fields |= {FIELD_MIN: low, FIELD_MAX: high}
        rows.append((int(entry["start"]) * 1_000_000, fields))
    return rows


# --- CSV --------------------------------------------------------------------

_DATE = re.compile(
    r"^(?:(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})|(\d{1,2})\.(\d{1,2})\.(\d{2,4}))"
    r"(?:[T ,]+(\d{1,2}):(\d{2})(?::(\d{2})(?:[.,](\d{1,9}))?)?)?\s*"
    r"(Z|[+-]\d{2}:?\d{2})?$"
)
_CLOCK = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?")
_NUMBER = re.compile(r"^\s*([+-]?[\d.,' ]*\d(?:[eE][+-]?\d+)?)\s*([^\d\s].*)?$")


def parse_time(text: str, zone: tzinfo) -> int | None:
    """Nanoseconds of a date in one of the usual notations."""
    text = text.strip()
    if text.isdigit() and 9 <= len(text) <= 19:
        # Seconds, milli-, micro- or nanoseconds since 1970
        number = int(text)
        for limit, factor in ((1e11, 10**9), (1e14, 10**6), (1e17, 1000), (1e20, 1)):
            if number < limit:
                return number * factor
    if (match := _DATE.match(text)) is None:
        return None
    y, m, d, day, month, year, hour, minute, second, rest, offset = match.groups()
    if y is None:
        y, m, d = year, month, day
        if len(y) == 2:
            y = "20" + y
    try:
        moment = datetime(
            int(y), int(m), int(d), int(hour or 0), int(minute or 0), int(second or 0)
        )
        if offset:
            sign = offset.replace(":", "")
            moment = datetime.strptime(
                f"{moment:%Y%m%d%H%M%S}{'+0000' if sign == 'Z' else sign}",
                "%Y%m%d%H%M%S%z",
            )
        else:
            moment = moment.replace(tzinfo=zone)
        seconds = int(moment.timestamp())
    except (ValueError, OverflowError):
        return None
    return seconds * SECOND + int((rest or "0").ljust(9, "0"))


def parse_value(text: str) -> float | None:
    """A number, also with decimal comma and with its unit."""
    if (match := _NUMBER.match(text)) is None:
        return None
    number = match[1].replace(" ", "").replace("'", "")
    comma, dot = number.rfind(","), number.rfind(".")
    if comma > dot:
        number = number.replace(".", "").replace(",", ".")
    elif comma >= 0 or number.count(".") > 1:
        number = number.replace(",", "")
        if number.count(".") > 1:
            number = number.replace(".", "")
    try:
        value = float(number)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


class CsvFile:
    """An uploaded file, its structure is guessed and can be corrected."""

    def __init__(self, path: Path, zone: tzinfo) -> None:
        self._path = path
        self._zone = zone
        with open(path, "rb") as file:
            head = file.read(SAMPLE_BYTES)
        if not head.strip():
            raise SourceError("Die Datei ist leer.")
        self._encoding = "utf-16" if head[:2] in (b"\xff\xfe", b"\xfe\xff") else ""
        if not self._encoding:
            try:
                # The last character can be cut off
                head[: head.rfind(b"\n") + 1 or None].decode("utf-8")
                self._encoding = "utf-8-sig"
            except UnicodeDecodeError:
                self._encoding = "cp1252"
        lines = [
            line
            for line in head.decode(self._encoding, "replace").splitlines()
            if line.strip()
        ][:SAMPLE_ROWS]
        self._delimiter = max(
            ";\t,|", key=lambda c: (min(line.count(c) for line in lines[:20]), c == ";")
        )
        rows = list(csv.reader(lines, delimiter=self._delimiter))
        width = max(map(len, rows))
        first = rows[0] + [""] * (width - len(rows[0]))
        self._header = not any(parse_time(cell, zone) for cell in first)
        data = rows[1:] if self._header else rows
        if not data:
            raise SourceError("Die Datei enthält keine Zeilen mit Werten.")
        self.columns = [
            {
                "name": (first[i].strip() if self._header else "") or f"Spalte {i + 1}",
                "example": next((r[i] for r in data if i < len(r) and r[i]), ""),
            }
            for i in range(width)
        ]

        def share(test: Any) -> list[float]:
            return [
                sum(i < len(row) and bool(test(row[i])) for row in data) / len(data)
                for i in range(width)
            ]

        times = share(lambda text: parse_time(text, zone) is not None)
        clocks = share(lambda text: _CLOCK.match(text.strip()))
        numbers = share(lambda text: parse_value(text) is not None)
        self.time = max(range(width), key=lambda i: (times[i], -i))
        if times[self.time] < 0.5:
            raise SourceError("In der Datei ist keine Spalte mit Datum und Uhrzeit.")
        # Date and time in two columns
        following = self.time + 1
        self.clock = following if following < width and clocks[following] > 0.5 else None
        rest = [i for i in range(width) if i not in (self.time, self.clock)]
        if not rest:
            raise SourceError("In der Datei ist keine Spalte mit Werten.")
        named = [
            i
            for i in rest
            if self.columns[i]["name"].lower() in ("value", "wert", "state", "mean")
        ]
        self.value = (
            named[0]
            if named
            else max(rest, key=lambda i: (numbers[i], times[i] < 0.5, -i))
        )
        # A file with several entities, as exported by HA
        self.name = next(
            (
                i
                for i in rest
                if i != self.value
                and self.columns[i]["name"].lower()
                in ("entity_id", "statistic_id", "id", "name", "sensor", "series")
            ),
            None,
        )
        self.names: list[str] = []
        self.skipped = 0

    def _rows(self) -> Iterator[list[str]]:
        with open(
            self._path, encoding=self._encoding, errors="replace", newline=""
        ) as file:
            reader = csv.reader(file, delimiter=self._delimiter)
            if self._header:
                next(reader, None)
            try:
                yield from reader
            except csv.Error as err:
                raise SourceError(f"Die Datei ist beschädigt: {err}") from err

    def read(self, only: str = "") -> list[Row]:
        """All rows with a time and a value."""
        rows: list[Row] = []
        names: set[str] = set()
        self.skipped = 0
        for cells in self._rows():
            if not any(cells):
                continue
            if len(rows) >= CSV_ROWS:
                raise SourceError("Die Datei hat mehr als 5 Millionen Zeilen.")
            if self.name is not None and self.name < len(cells):
                name = cells[self.name]
                if len(names) < 500:
                    names.add(name)
                if only and name != only:
                    continue
            try:
                moment = cells[self.time]
                if self.clock is not None:
                    moment = f"{moment.strip()} {cells[self.clock].strip()}"
                text = cells[self.value].strip()
            except IndexError:
                self.skipped += 1
                continue
            ts = parse_time(moment, self._zone)
            if ts is None or text.lower() in (
                "",
                "unknown",
                "unavailable",
                "null",
                "nan",
            ):
                self.skipped += 1
                continue
            number = parse_value(text)
            if number is not None:
                rows.append((ts, {FIELD_VALUE: number}))
            elif (pair := pair_number(text)) is not None:
                rows.append((ts, {FIELD_STATE: text, FIELD_VALUE: pair}))
            else:
                rows.append((ts, {FIELD_STATE: text}))
        self.names = sorted(names)
        return rows


def utc_iso(ts: int) -> str:
    """ISO time for requests to Home Assistant."""
    return datetime.fromtimestamp(ts / SECOND, UTC).isoformat()
