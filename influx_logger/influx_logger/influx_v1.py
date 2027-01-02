"""All access to InfluxDB 1.x. Another version only needs a class like this."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
import contextlib
from dataclasses import dataclass
import logging
import re
from typing import Any

import aiohttp

from .lineproto import Point
from .overview import HOUR, Bucket, Overview, merge

_LOGGER = logging.getLogger(__name__)

TIMEOUT = aiohttp.ClientTimeout(total=30, connect=5)
# Counting and deleting in a large database can take a while
PATIENT = aiohttp.ClientTimeout(total=600, connect=5)
CHUNK = 10_000
# First period read at once, adapts to the number of points
WINDOW = 86_400 * 1_000_000_000
DAY_NS = 86_400 * 1_000_000_000
# Slots of a chart, larger ranges are reduced to the extremes of each slot
CHART_WIDTH = 500
TEXTS_PER_CHART = 30
# A long range is read in parts, some of them at the same time
PARTS = 24
PARALLEL = 4

_FIELD_ORDER = {"float": 0, "integer": 1, "string": 2, "boolean": 3}


class InfluxError(Exception):
    """The database refused a request. Trying again later can help."""


class InfluxUnreachable(InfluxError):
    """No usable answer from the database."""


class InfluxTooLarge(InfluxError):
    """More data than the server accepts in one request."""


class InfluxRejected(InfluxError):
    """Single values were refused, sending them again is pointless."""


@dataclass(frozen=True, slots=True)
class Connection:
    """How to reach the database."""

    url: str = ""
    database: str = ""
    username: str = ""
    password: str = ""

    @property
    def complete(self) -> bool:
        """Address and database are set."""
        return bool(self.url and self.database)


def ident(name: str) -> str:
    """Quote an identifier for InfluxQL."""
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def text(value: str) -> str:
    """Quote a string for InfluxQL."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


class InfluxV1:
    """Client for InfluxDB 1.x with user and password."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        connection: Connection,
        overview: Overview | None = None,
    ) -> None:
        self._session = session
        self.connection = connection
        self.overview = overview
        self.version = ""
        # Measurements that were changed by an intervention, for the sizes
        self.changed: set[str] = set()

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, str],
        data: bytes | None = None,
        timeout: aiohttp.ClientTimeout = TIMEOUT,
    ) -> tuple[int, Any]:
        connection = self.connection
        headers = {}
        if connection.username:
            headers["Authorization"] = aiohttp.encode_basic_auth(
                connection.username, connection.password
            )
        url = connection.url.rstrip("/") + path
        try:
            async with self._session.request(
                method, url, params=params, data=data, headers=headers, timeout=timeout
            ) as response:
                self.version = response.headers.get("X-Influxdb-Version", self.version)
                if response.status == 204:
                    return 204, None
                try:
                    body = await response.json(content_type=None)
                except ValueError:
                    body = None
                return response.status, body
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as err:
            raise InfluxUnreachable(str(err) or type(err).__name__) from err

    @staticmethod
    def _message(status: int, body: Any) -> str:
        if isinstance(body, dict) and body.get("error"):
            return str(body["error"])
        return f"HTTP {status}"

    def touch(self, measurement: str, start: int = 0, end: int = 2**62) -> None:
        """Stored values are about to change, forget what was remembered."""
        self.changed.add(measurement)
        if self.overview:
            self.overview.touch(measurement, start, end)

    def touch_points(self, points: list[Point]) -> None:
        """Like touch, for points that are about to be written."""
        times: dict[str, list[int]] = {}
        for point in points:
            times.setdefault(point.measurement, []).append(point.ts)
        for name, found in times.items():
            self.touch(name, min(found), max(found))

    async def write(self, lines: list[str]) -> None:
        """Write lines. InfluxRejected: all valid lines were stored anyway."""
        status, body = await self._request(
            "POST",
            "/write",
            {"db": self.connection.database, "precision": "ns"},
            "\n".join(lines).encode(),
        )
        if status == 204:
            return
        message = self._message(status, body)
        if status == 400:
            raise InfluxRejected(message)
        if status == 413:
            raise InfluxTooLarge(message)
        if status >= 500:
            raise InfluxUnreachable(message)
        raise InfluxError(message)

    async def query(
        self, statement: str, write: bool = False, patient: bool = False
    ) -> list[dict[str, Any]]:
        """Run InfluxQL, one result per statement."""
        status, body = await self._request(
            "POST" if write else "GET",
            "/query",
            {"db": self.connection.database, "epoch": "ns", "q": statement},
            timeout=PATIENT if patient or write else TIMEOUT,
        )
        if status != 200 or not isinstance(body, dict):
            message = self._message(status, body)
            if status >= 500:
                raise InfluxUnreachable(message)
            raise InfluxError(message)
        results = body.get("results", [])
        for result in results:
            if "error" in result:
                raise InfluxError(result["error"])
        return results

    async def check(self) -> bool:
        """Test access. False: database missing, or the user has no rights for it."""
        return self.connection.database in await self.databases()

    @staticmethod
    def _names(results: list[dict[str, Any]]) -> list[str]:
        return [
            row[0]
            for series in results[0].get("series", [])
            for row in series.get("values", [])
        ]

    async def databases(self) -> list[str]:
        """Databases this user may see."""
        return self._names(await self.query("SHOW DATABASES"))

    async def measurements(self) -> list[str]:
        """All measurements of the database."""
        return self._names(await self.query("SHOW MEASUREMENTS"))

    async def newest(self) -> dict[str, int]:
        """Time of the newest point of every measurement."""
        results = await self.query(
            "SELECT * FROM /.*/ ORDER BY time DESC LIMIT 1", patient=True
        )
        return {x["name"]: x["values"][0][0] for x in results[0].get("series", [])}

    async def create_database(self) -> None:
        """Create the configured database."""
        await self.query(f"CREATE DATABASE {ident(self.connection.database)}", write=True)

    async def last_points(
        self, measurements: Iterable[str], since: int
    ) -> dict[str, tuple[int, Any]]:
        """Time and number of the newest point of each measurement."""
        names = sorted(set(measurements))
        result: dict[str, tuple[int, Any]] = {}
        for i in range(0, len(names), 50):
            source = ",".join(ident(name) for name in names[i : i + 50])
            for answer in await self.query(
                f'SELECT "value","state" FROM {source} WHERE time >= {since}'
                " ORDER BY time DESC LIMIT 1"
            ):
                for series in answer.get("series", []):
                    result[series["name"]] = tuple(series["values"][0][:2])
        return result

    async def neighbour(self, measurement: str, ts: int, before: bool) -> int | None:
        """Time of the nearest point before or from a moment on."""
        sign, order = ("<", "DESC") if before else (">=", "ASC")
        results = await self.query(
            f"SELECT * FROM {ident(measurement)} WHERE time {sign} {int(ts)}"
            f" ORDER BY time {order} LIMIT 1"
        )
        series = results[0].get("series")
        return series[0]["values"][0][0] if series else None

    async def number_before(self, measurement: str, ts: int) -> float | None:
        """The number right before a moment."""
        found = await self.point_before(measurement, ts, "value")
        return found[1] if found else None

    async def point_before(
        self, measurement: str, ts: int, name: str
    ) -> tuple[int, float] | None:
        """Time and number right before a moment."""
        results = await self.query(
            f"SELECT {ident(name)} FROM {ident(measurement)} WHERE time < {int(ts)}"
            " ORDER BY time DESC LIMIT 1"
        )
        series = results[0].get("series")
        return tuple(series[0]["values"][0]) if series else None

    async def _field_types(self, measurement: str) -> dict[str, str]:
        found = await self.all_fields(f" FROM {ident(measurement)}")
        return found.get(measurement, {})

    async def all_fields(self, source: str = "") -> dict[str, dict[str, str]]:
        """Fields with their type of every measurement."""
        found: dict[str, dict[str, str]] = {}
        results = await self.query(f"SHOW FIELD KEYS{source}")
        for series in results[0].get("series", []):
            types = found.setdefault(series["name"], {})
            for name, kind in series["values"]:
                known = types.get(name)
                if known is None or _FIELD_ORDER.get(kind, 9) < _FIELD_ORDER.get(
                    known, 9
                ):
                    types[name] = kind
        return found

    @staticmethod
    def _range(start: int, end: int) -> str:
        return f"time >= {int(start)} AND time <= {int(end)}"

    async def fields(self, measurement: str) -> dict[str, str]:
        """All fields that were ever written, with their type."""
        return await self._field_types(measurement)

    async def extent(self, measurement: str, names: list[str]) -> tuple[int, int] | None:
        """Times of the first and the last value of some fields."""
        keys = ",".join(map(ident, names))
        results = await self.query(
            ";".join(
                f"SELECT {keys} FROM {ident(measurement)} ORDER BY time {order} LIMIT 1"
                for order in ("ASC", "DESC")
            )
        )
        found = [x["series"][0]["values"][0][0] for x in results if x.get("series")]
        return (found[0], found[1]) if len(found) == 2 else None

    async def summary(
        self, measurement: str, names: list[str], start: int, end: int
    ) -> dict[str, Any]:
        """First, last, smallest, largest value and number of points.

        names are the fields of one value: a change of "store as" can spread it
        over several fields, texts mostly have a number too.
        """
        result: dict[str, Any] = {"count": 0, "first": None, "last": None}
        result |= {"min": None, "max": None, "min_at": None, "max_at": None}
        result["chart"] = []
        types = await self._field_types(measurement)
        known = [name for name in names if name in types]
        if not known:
            return result
        where = f"FROM {ident(measurement)} WHERE {self._range(start, end)}"
        keys = ",".join(map(ident, known))
        numbers = [n for n in known if types[n] in ("float", "integer")]

        async def rows(more: str) -> list[list[Any]]:
            answer = await self.query(f"SELECT {keys} {where} {more}", patient=True)
            return answer[0]["series"][0]["values"] if answer[0].get("series") else []

        def text_and_number(row: list[Any]) -> tuple[float | None, str | None]:
            number = text = None
            for value in row:
                if isinstance(value, str):
                    text = value
                elif value is not None and number is None:
                    number = int(value) if isinstance(value, bool) else value
            return number, text

        def shown(row: list[Any]) -> dict[str, Any]:
            number, text = text_and_number(row[1:])
            return {"t": row[0], "v": number, "s": text}

        few = 4 * CHART_WIDTH
        found = await rows(f"ORDER BY time LIMIT {few + 1}")
        if not found:
            return result
        result["first"] = shown(found[0])
        if len(found) <= few:
            result["last"], result["count"] = shown(found[-1]), len(found)
            if numbers:
                at = known.index(numbers[0]) + 1
                valid = [(row[at], row[0]) for row in found if row[at] is not None]
                if valid:
                    result["min"], result["min_at"] = min(valid)
                    high = max(value for value, _ in valid)
                    result["max"] = high
                    result["max_at"] = next(ts for value, ts in valid if value == high)
            for row in found:
                number, text = text_and_number(row[1:])
                # The text is the original, its number can have changed
                result["chart"].append((row[0], number if text is None else text))
            return result
        last = (await rows("ORDER BY time DESC LIMIT 1"))[0]
        result["last"] = shown(last)
        # Empty time before and after would only cost resolution
        start, end = found[0][0], last[0]
        where = f"FROM {ident(measurement)} WHERE {self._range(start, end)}"
        slot = max(1, (end - start) // CHART_WIDTH)
        others = [name for name in known if name not in numbers[:1]]
        counts = {
            name: await self.count_field(measurement, name, self._range(start, end))
            for name in others
        }
        texts = [name for name in known if types[name] == "string"]
        for name in texts:
            if counts[name]:
                result["chart"] += await self._text_chart(where, name, slot)
        taken = {point[0] // slot for point in result["chart"]}
        for name in others:
            if name not in texts and counts[name]:
                chart = await self._number_chart(where, name, types[name], slot)
                result["chart"] += [p for p in chart if p[0] // slot not in taken]
        if numbers:
            name = numbers[0]
            width, buckets = await self.buckets(measurement, name, start, end, slot)
            counts[name] = sum(bucket[3] for bucket in buckets)
            for time, low, high, _ in buckets:
                if time // slot in taken:
                    continue
                result["chart"].append((time, low))
                if high != low:
                    result["chart"].append((time + width // 2, high))
            if buckets:
                extremes = (
                    min(buckets, key=lambda x: x[1]),
                    max(buckets, key=lambda x: x[2]),
                )
                for function, bucket in zip(("min", "max"), extremes, strict=True):
                    span = self._range(
                        max(start, bucket[0]), min(end, bucket[0] + width - 1)
                    )
                    answer = await self.query(
                        f"SELECT {function}({ident(name)}) FROM {ident(measurement)}"
                        f" WHERE {span}",
                        patient=True,
                    )
                    if series := answer[0].get("series"):
                        at, value = series[0]["values"][0]
                        result[function], result[f"{function}_at"] = value, at
        with_text = sum(counts[name] for name in texts)
        with_number = sum(counts[name] for name in known if name not in texts)
        # Most texts have a number too and must not count twice
        result["count"] = max(with_number, with_text)
        result["chart"] = sorted(
            ((min(max(ts, start), end), value) for ts, value in result["chart"]),
            key=lambda point: point[0],
        )
        return result

    async def buckets(
        self, measurement: str, name: str, start: int, end: int, slot: int
    ) -> tuple[int, list[Bucket]]:
        """Extremes and number of values per slot, returns the real slot length.

        Long ranges consist of whole hours, which are remembered.
        """
        if slot < HOUR:
            return slot, await self._extremes(measurement, name, start, end, slot)
        width = -(-slot // HOUR) * HOUR

        async def read(begin: int, until: int) -> list[Bucket]:
            return await self._extremes(measurement, name, begin, until, HOUR)

        first, last = -(-start // HOUR) * HOUR, (end + 1) // HOUR * HOUR
        if self.overview is None:
            return width, merge(await read(start, end), width)
        source = f"{self.connection.url}\n{self.connection.database}"
        rows = await self.overview.hours(source, measurement, name, (first, last), read)
        if start < first:
            rows = await read(start, first - 1) + rows
        if end >= last:
            rows += await read(last, end)
        return width, merge(rows, width)

    async def _extremes(
        self, measurement: str, name: str, start: int, end: int, slot: int
    ) -> list[Bucket]:
        key = ident(name)
        return [
            (row[0], float(row[1]), float(row[2]), row[3])
            for row in await self._grouped(
                measurement, f"min({key}),max({key}),count({key})", start, end, slot
            )
            if row[3]
        ]

    async def _grouped(
        self, measurement: str, what: str, start: int, end: int, slot: int
    ) -> list[list[Any]]:
        """One row per slot, a long range is read in parts at the same time."""
        parts = min(PARTS, max(1, (end - start) // DAY_NS))
        size = (end - start) // parts + slot
        limit = asyncio.Semaphore(PARALLEL)

        async def part(begin: int, until: int) -> list[list[Any]]:
            async with limit:
                answer = await self.query(
                    f"SELECT {what} FROM {ident(measurement)}"
                    f" WHERE {self._range(begin, until)}"
                    f" GROUP BY time({slot}ns) fill(none)",
                    patient=True,
                )
            return [
                row for series in answer[0].get("series", []) for row in series["values"]
            ]

        ranges = []
        begin = start
        while begin <= end:
            # No slot is cut in two
            until = min(end, (begin + size) // slot * slot - 1)
            ranges.append(part(begin, until))
            begin = until + 1
        return [row for rows in await asyncio.gather(*ranges) for row in rows]

    async def _number_chart(
        self, where: str, name: str, kind: str, slot: int
    ) -> list[tuple[int, float]]:
        """Large ranges as minimum and maximum per slot."""
        key = ident(name)
        if kind == "boolean":
            # No minimum for true/false
            ends = await self._ends(where, name, slot)
            return [(time, int(value)) for time, value in ends]
        results = await self.query(
            f"SELECT min({key}),max({key}) {where} GROUP BY time({slot}ns) fill(none)"
        )
        points: list[tuple[int, float]] = []
        for series in results[0].get("series", []):
            for time, low, high in series["values"]:
                points.append((time, float(low)))
                if high != low:
                    points.append((time + slot // 2, float(high)))
        return points

    async def _ends(self, where: str, name: str, slot: int) -> list[tuple[int, Any]]:
        key = ident(name)
        results = await self.query(
            f"SELECT first({key}),last({key}) {where} GROUP BY time({slot}ns) fill(none)"
        )
        return [
            point
            for series in results[0].get("series", [])
            for time, first, last in series["values"]
            for point in ((time, first), (time + slot - 1, last))
        ]

    async def _text_chart(
        self, where: str, name: str, slot: int
    ) -> list[tuple[int, str]]:
        """Large ranges of texts: first, last and all short ones between them."""
        key = ident(name)
        points = await self._ends(where, name, slot)
        results = await self.query(f"SELECT count(distinct({key})) {where}")
        if results[0]["series"][0]["values"][0][1] > TEXTS_PER_CHART:
            return points
        results = await self.query(
            f"SELECT distinct({key}) {where} GROUP BY time({slot}ns) fill(none)"
        )
        found: dict[int, list[str]] = {}
        for series in results[0].get("series", []):
            for time, value in series["values"]:
                found.setdefault(time, []).append(value)
        ends = dict(points)
        for time, values in found.items():
            shown = {ends.get(time), ends.get(time + slot - 1)}
            between = [value for value in values if value not in shown]
            points += [
                (time + slot * (i + 1) // (len(between) + 1) - 1, value)
                for i, value in enumerate(between)
            ]
        return points

    async def field_times(
        self, measurement: str, names: list[str], start: int, end: int, limit: int
    ) -> list[int]:
        """Times of the newest values of some fields."""
        results = await self.query(
            f"SELECT {','.join(map(ident, names))} FROM {ident(measurement)}"
            f" WHERE {self._range(start, end)} ORDER BY time DESC LIMIT {int(limit)}"
        )
        return [
            row[0] for series in results[0].get("series", []) for row in series["values"]
        ]

    async def count_field(self, measurement: str, name: str, condition: str) -> int:
        """Number of values under a condition."""
        results = await self.query(
            f"SELECT count({ident(name)}) FROM {ident(measurement)} WHERE {condition}",
            patient=True,
        )
        series = results[0].get("series")
        return series[0]["values"][0][1] if series else 0

    async def count(
        self, measurement: str, names: list[str], start: int, end: int
    ) -> int:
        """Points with one of the fields, texts with a number count once."""
        counts = [
            await self.count_field(measurement, name, self._range(start, end))
            for name in names
        ]
        return max(counts, default=0)

    async def counts(
        self, measurement: str, start: int = 0, end: int = 2**62
    ) -> dict[str, int]:
        """Number of values of every field, leaves out empty ones."""
        results = await self.query(
            f"SELECT count(*) FROM {ident(measurement)} WHERE {self._range(start, end)}",
            patient=True,
        )
        if not (series := results[0].get("series")):
            return {}
        names = [name.removeprefix("count_") for name in series[0]["columns"]]
        row = zip(names, series[0]["values"][0], strict=True)
        return {name: count for name, count in list(row)[1:] if count}

    async def copy_range(self, source: str, target: str, start: int, end: int) -> int:
        """Copy all points incl. tags inside the database, returns their number."""
        self.touch(target, start, end)
        results = await self.query(
            f"SELECT * INTO {ident(target)} FROM {ident(source)}"
            f" WHERE {self._range(start, end)} GROUP BY *",
            write=True,
        )
        series = results[0].get("series")
        return series[0]["values"][0][1] if series else 0

    async def slots(
        self, measurement: str, name: str, start: int, end: int, seconds: int
    ) -> list[tuple[int, int]]:
        """Time slots that contain values, with their number."""
        results = await self.query(
            f"SELECT count({ident(name)}) FROM {ident(measurement)}"
            f" WHERE {self._range(start, end)} GROUP BY time({int(seconds)}s) fill(none)",
            patient=True,
        )
        return [
            (row[0], row[1])
            for series in results[0].get("series", [])
            for row in series["values"]
            if row[1]
        ]

    async def slot_count(
        self, measurement: str, name: str, start: int, end: int, seconds: int
    ) -> int:
        """How many time slots contain values, counted by the database."""
        results = await self.query(
            f"SELECT count(n) FROM (SELECT count({ident(name)}) AS n"
            f" FROM {ident(measurement)} WHERE {self._range(start, end)}"
            f" GROUP BY time({int(seconds)}s) fill(none))",
            patient=True,
        )
        series = results[0].get("series")
        return series[0]["values"][0][1] if series else 0

    async def liveliest(
        self, measurement: str, name: str, start: int, end: int, seconds: int
    ) -> int | None:
        """Start of the time slot in which a number varies most."""
        rows = await self._grouped(
            measurement, f"spread({ident(name)})", start, end, seconds * 10**9
        )
        best = max(rows, key=lambda row: (row[1] or 0, row[0]), default=None)
        return best[0] if best and best[1] else None

    async def occupied(
        self, measurements: list[str], start: int, end: int, seconds: int
    ) -> dict[str, list[int]]:
        """Time slots with a number, for many measurements at once."""
        result: dict[str, list[int]] = {}
        for i in range(0, len(measurements), 50):
            source = ",".join(ident(name) for name in measurements[i : i + 50])
            answer = await self.query(
                f"SELECT count({ident('value')}) FROM {source}"
                f" WHERE {self._range(start, end)}"
                f" GROUP BY time({int(seconds)}s) fill(none)",
                patient=True,
            )
            for series in answer[0].get("series", []):
                result[series["name"]] = [row[0] for row in series["values"] if row[1]]
        return result

    async def means(
        self, measurement: str, name: str, start: int, end: int, seconds: int
    ) -> dict[int, float]:
        """Mean of a number per time slot."""
        what = f"mean({ident(name)})"
        rows = await self._grouped(measurement, what, start, end, seconds * 10**9)
        return {row[0]: float(row[1]) for row in rows if row[1] is not None}

    async def means_and_last(
        self, measurement: str, name: str, start: int, end: int, seconds: int
    ) -> dict[int, tuple[float, float]]:
        """Mean and last number per time slot."""
        what = f"mean({ident(name)}),last({ident(name)})"
        rows = await self._grouped(measurement, what, start, end, seconds * 10**9)
        return {
            row[0]: (float(row[1]), float(row[2])) for row in rows if row[1] is not None
        }

    async def hourly(
        self, measurement: str, what: str, start: int, end: int, shift: int = 0
    ) -> list[list[Any]]:
        """One row per hour. shift: nanoseconds the hours begin later."""
        hour = 3600 * 10**9
        parts = max(1, (end - start) // (365 * DAY_NS) + 1)
        size = ((end - start) // parts // hour + 1) * hour
        begin = (start - shift) // hour * hour + shift
        rows: list[list[Any]] = []
        while begin <= end:
            until = min(end, begin + size - 1)
            answer = await self.query(
                f"SELECT {what} FROM {ident(measurement)}"
                f" WHERE {self._range(max(start, begin), until)}"
                f" GROUP BY time(1h,{int(shift)}ns) fill(none)",
                patient=True,
            )
            for series in answer[0].get("series", []):
                rows += [[row[0] - shift, *row[1:]] for row in series["values"]]
            begin = until + 1
        return rows

    async def largest_rise(
        self, measurement: str, name: str, start: int, end: int
    ) -> float:
        """Most that a number grows from one point to the next."""
        results = await self.query(
            f"SELECT max(d) FROM (SELECT difference({ident(name)}) AS d"
            f" FROM {ident(measurement)} WHERE {self._range(start, end)})",
            patient=True,
        )
        series = results[0].get("series")
        return float(series[0]["values"][0][1] or 0) if series else 0.0

    async def texts(self, measurement: str, name: str, limit: int) -> list[Any]:
        """Different texts or numbers of a field."""
        answer = await self.query(
            f"SELECT distinct({ident(name)}) FROM {ident(measurement)} LIMIT {limit}",
            patient=True,
        )
        return [
            row[1] for series in answer[0].get("series", []) for row in series["values"]
        ]

    async def recent(
        self, measurements: list[str], since: int, seconds: int
    ) -> dict[str, list[tuple[int, float]]]:
        """Last number per time slot of many measurements at once."""
        result: dict[str, list[tuple[int, float]]] = {}
        for i in range(0, len(measurements), 50):
            source = ",".join(ident(name) for name in measurements[i : i + 50])
            answer = await self.query(
                f"SELECT last({ident('value')}) FROM {source} WHERE time >= {int(since)}"
                f" GROUP BY time({int(seconds)}s) fill(none)"
            )
            for series in answer[0].get("series", []):
                result[series["name"]] = [
                    (row[0], float(row[1]))
                    for row in series["values"]
                    if isinstance(row[1], (int, float))
                ]
        return result

    async def facts(self) -> dict[str, Any]:
        """What the database tells about itself."""
        name = self.connection.database
        database = ident(name)
        policies, measurements, series = [
            answer.get("series", [{}])[0]
            for answer in await self.query(
                f"SHOW RETENTION POLICIES ON {database};"
                f"SHOW MEASUREMENT CARDINALITY ON {database};"
                f"SHOW SERIES CARDINALITY ON {database}"
            )
        ]
        columns = policies.get("columns", [])
        rows = [dict(zip(columns, row, strict=True)) for row in policies["values"]]
        policy = next((row for row in rows if row["default"]), {})
        result = {
            "database": name,
            "policy": policy.get("name"),
            "retention": policy.get("duration"),
            "measurements": measurements.get("values", [[0]])[0][0],
            "series": series.get("values", [[0]])[0][0],
        }
        ends: list[int] = []
        for order in ("ASC", "DESC"):
            answer = await self.query(f"SELECT * FROM /.*/ ORDER BY time {order} LIMIT 1")
            times = [x["values"][0][0] for x in answer[0].get("series", [])]
            if times:
                ends.append(min(times) if order == "ASC" else max(times))
        result["first"], result["last"] = ends if len(ends) == 2 else (None, None)
        with contextlib.suppress(InfluxUnreachable):
            if (size := await self.disk_size()) is not None:
                return result | {"size": size}
        return result | await self._size(name)

    async def disk_size(self) -> int | None:
        """Size of the database from the statistics page, needs no special rights."""
        status, body = await self._request("GET", "/debug/vars", {})
        if status != 200 or not isinstance(body, dict):
            return None
        sizes = [
            entry["values"].get("diskBytes", 0)
            for key, entry in body.items()
            if key.startswith("shard:")
            and entry.get("tags", {}).get("database") == self.connection.database
        ]
        return int(sum(sizes)) if sizes else None

    async def _size(self, database: str) -> dict[str, Any]:
        """Size on disk. Only for users who may read the internal database."""

        async def size(back: str) -> int | None:
            results = await self.query(
                'SELECT sum("size") FROM (SELECT last("diskBytes") AS "size"'
                f' FROM "_internal".."shard" WHERE "database" = {text(database)}'
                f" AND time > now() - {back} AND time <= now() - {back} + 10m"
                ' GROUP BY "id")'
            )
            series = results[0].get("series")
            return int(series[0]["values"][0][1]) if series else None

        try:
            now = await size("10m")
        except InfluxUnreachable:
            raise
        except InfluxError as err:
            return {"size": None, "size_error": str(err)}
        # InfluxDB keeps these numbers for seven days
        for back, days in (("6d", 6), ("1d", 1)):
            before = await size(back) if now is not None else None
            if before is not None:
                return {"size": now, "growth": (now - before) / days, "days": days}
        return {"size": now, "growth": None}

    async def points(
        self,
        measurement: str,
        start: int,
        end: int,
        limit: int | None = None,
        newest_first: bool = False,
        condition: str = "",
    ) -> list[Point]:
        """Complete points incl. tags, exactly as stored."""
        types = await self._field_types(measurement)
        order = "DESC" if newest_first else "ASC"
        suffix = f" LIMIT {int(limit)}" if limit else ""
        results = await self.query(
            f"SELECT * FROM {ident(measurement)} WHERE {self._range(start, end)}"
            f"{condition} GROUP BY * ORDER BY time {order}{suffix}"
        )
        integers = frozenset(name for name, kind in types.items() if kind == "integer")
        found: list[Point] = []
        for series in results[0].get("series", []):
            tags = {k: v for k, v in series.get("tags", {}).items() if v != ""}
            columns = series["columns"]
            for row in series["values"]:
                values = {
                    name: value
                    for name, value in zip(columns[1:], row[1:], strict=True)
                    if value is not None
                }
                found.append(Point(measurement, tags, values, row[0], integers))
        found.sort(key=lambda point: point.ts, reverse=newest_first)
        return found[:limit] if limit else found

    async def iter_points(
        self, measurement: str, start: int, end: int, condition: str = ""
    ) -> AsyncIterator[list[Point]]:
        """All points of a range in portions, oldest first.

        Read in windows: InfluxDB opens everything up to the end of the range for
        each portion, which takes minutes for some million points.
        """
        window = WINDOW
        while start <= end:
            until = min(end, start + window)
            chunk = await self.points(
                measurement, start, until, CHUNK, condition=condition
            )
            if not chunk:
                if until == end:
                    return
                following = await self.neighbour(measurement, until + 1, before=False)
                if following is None:
                    return
                # The next points can all be excluded by the condition
                start = max(following, until + 1)
                window *= 2
                continue
            if len(chunk) < CHUNK // 4:
                window *= 2
            elif len(chunk) >= CHUNK:
                window = max(window // 2, WINDOW // 64)
            full = len(chunk) >= CHUNK
            if full:
                # Several series can share the last timestamp, fetch it as a whole
                last = chunk[-1].ts
                chunk = [point for point in chunk if point.ts < last]
                chunk += await self.points(measurement, last, last, condition=condition)
            yield chunk
            # Without a full portion the window is read completely
            start = chunk[-1].ts + 1 if full else until + 1
            await asyncio.sleep(0)

    async def tag_keys(self, measurement: str) -> list[str]:
        """Names of all tags of a measurement."""
        results = await self.query(f"SHOW TAG KEYS FROM {ident(measurement)}")
        return [
            row[0] for series in results[0].get("series", []) for row in series["values"]
        ]

    async def delete_points(
        self, measurement: str, targets: list[tuple[int, dict[str, str]]]
    ) -> None:
        """Delete single points, identified by time and tags."""
        times = [ts for ts, _ in targets]
        self.touch(measurement, min(times), max(times))
        keys = await self.tag_keys(measurement)
        statements = []
        for ts, tags in targets:
            # A missing tag is compared with an empty text
            conditions = "".join(
                f" AND {ident(key)} = {text(tags.get(key, ''))}" for key in keys
            )
            statements.append(
                f"DELETE FROM {ident(measurement)} WHERE time = {int(ts)}{conditions}"
            )
        for i in range(0, len(statements), 20):
            await self.query(";".join(statements[i : i + 20]), write=True)

    async def delete_range(self, measurement: str, start: int, end: int) -> None:
        """Delete everything in a time range."""
        self.touch(measurement, start, end)
        await self.query(
            f"DELETE FROM {ident(measurement)} WHERE {self._range(start, end)}",
            write=True,
        )

    async def delete_tagged(self, measurement: str, source: str) -> None:
        """Delete all points that were added by one job."""
        self.touch(measurement)
        await self.query(
            f"DELETE FROM {ident(measurement)} WHERE {ident('source')} = {text(source)}",
            write=True,
        )

    async def drop(self, measurement: str) -> None:
        """Delete a measurement as a whole, it also disappears from all lists."""
        self.touch(measurement)
        await self.query(f"DELETE FROM {ident(measurement)}", write=True)


_CONFLICT = re.compile(r'input field "(.+?)" on measurement "(.+?)" is type (\w+)')


def conflict(message: str) -> tuple[str, str] | None:
    """Measurement and field of a refused type."""
    match = _CONFLICT.search(message)
    return (match[2], match[1]) if match else None
