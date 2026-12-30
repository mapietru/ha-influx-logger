"""All access to InfluxDB 1.x. Another version only needs a class like this."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
import logging
import re
from typing import Any

import aiohttp

from .lineproto import Point

_LOGGER = logging.getLogger(__name__)

TIMEOUT = aiohttp.ClientTimeout(total=30, connect=5)
CHUNK = 10_000
DAY_NS = 86_400 * 1_000_000_000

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

    def __init__(self, session: aiohttp.ClientSession, connection: Connection) -> None:
        self._session = session
        self.connection = connection
        self.version = ""

    async def _request(
        self, method: str, path: str, params: dict[str, str], data: bytes | None = None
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
                method, url, params=params, data=data, headers=headers, timeout=TIMEOUT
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

    async def query(self, statement: str, write: bool = False) -> list[dict[str, Any]]:
        """Run InfluxQL, one result per statement."""
        status, body = await self._request(
            "POST" if write else "GET",
            "/query",
            {"db": self.connection.database, "epoch": "ns", "q": statement},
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
        results = await self.query("SHOW DATABASES")
        names = [
            row[0]
            for series in results[0].get("series", [])
            for row in series.get("values", [])
        ]
        return self.connection.database in names

    async def create_database(self) -> None:
        """Create the configured database."""
        await self.query(f"CREATE DATABASE {ident(self.connection.database)}", write=True)

    async def last_times(self, measurements: Iterable[str], since: int) -> dict[str, int]:
        """Time of the newest point of each measurement."""
        names = sorted(set(measurements))
        result: dict[str, int] = {}
        for i in range(0, len(names), 50):
            source = ",".join(ident(name) for name in names[i : i + 50])
            for answer in await self.query(
                f'SELECT "value","state" FROM {source} WHERE time >= {since}'
                " ORDER BY time DESC LIMIT 1"
            ):
                for series in answer.get("series", []):
                    result[series["name"]] = series["values"][0][0]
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

    async def _field_types(self, measurement: str) -> dict[str, str]:
        types: dict[str, str] = {}
        results = await self.query(f"SHOW FIELD KEYS FROM {ident(measurement)}")
        for series in results[0].get("series", []):
            for name, kind in series["values"]:
                known = types.get(name)
                if known is None or _FIELD_ORDER.get(kind, 9) < _FIELD_ORDER.get(
                    known, 9
                ):
                    types[name] = kind
        return types

    @staticmethod
    def _range(start: int, end: int) -> str:
        return f"time >= {int(start)} AND time <= {int(end)}"

    async def summary(self, measurement: str, start: int, end: int) -> dict[str, Any]:
        """First, last, smallest, largest value and number of points.

        A change of "store as" can spread the values over several fields.
        """
        types = await self._field_types(measurement)
        known = [name for name in ("value", "value_bool", "state") if name in types]
        result: dict[str, Any] = {"count": 0, "first": None, "last": None}
        result |= {"min": None, "max": None, "chart": []}
        if not known:
            return result
        where = f"FROM {ident(measurement)} WHERE {self._range(start, end)}"
        keys = ",".join(map(ident, known))
        statements = [
            f"SELECT {keys} {where} ORDER BY time {order} LIMIT 1"
            for order in ("ASC", "DESC")
        ]
        statements += [f"SELECT count({ident(name)}) {where}" for name in known]
        numeric = types.get("value") in ("float", "integer")
        if numeric:
            statements.append(f"SELECT min(value),max(value) {where}")
        rows = [
            answer["series"][0]["values"][0] if answer.get("series") else None
            for answer in await self.query(";".join(statements))
        ]
        for key, row in (("first", rows[0]), ("last", rows[1])):
            if row:
                found = dict(zip(known, row[1:], strict=True))
                value = found.get("value")
                if value is None and found.get("value_bool") is not None:
                    value = int(found["value_bool"])
                result[key] = {"t": row[0], "v": value, "s": found.get("state")}
        counts = {
            name: rows[2 + i][1] if rows[2 + i] else 0 for i, name in enumerate(known)
        }
        numbers = counts.get("value", 0) + counts.get("value_bool", 0)
        # Most texts have a number too and must not count twice
        result["count"] = max(numbers, counts.get("state", 0))
        if numeric and (row := rows[-1]):
            result["min"], result["max"] = row[1:]
        if numbers:
            fields = [n for n in known if n != "state" and counts[n]]
            for name in fields:
                result["chart"] += await self._chart(
                    measurement, name, start, end, counts[name]
                )
            result["chart"].sort(key=lambda point: point[0])
        return result

    async def _chart(
        self,
        measurement: str,
        name: str,
        start: int,
        end: int,
        count: int,
        width: int = 500,
    ) -> list[tuple[int, float]]:
        """Values for the chart, large ranges as minimum and maximum per slot."""
        key, source = ident(name), ident(measurement)
        where = self._range(start, end)
        if count <= 3 * width:
            results = await self.query(
                f"SELECT {key} FROM {source} WHERE {where} ORDER BY time"
            )
            return [
                (row[0], float(row[1]))
                for series in results[0].get("series", [])
                for row in series["values"]
                if row[1] is not None
            ]
        slot = max(1, (end - start) // width)
        results = await self.query(
            f"SELECT min({key}),max({key}) FROM {source} WHERE {where}"
            f" GROUP BY time({slot}ns) fill(none)"
        )
        points: list[tuple[int, float]] = []
        for series in results[0].get("series", []):
            for time, low, high in series["values"]:
                time = max(time, start)
                points.append((time, float(low)))
                if high != low:
                    points.append((time + slot // 2, float(high)))
        return points

    async def points(
        self,
        measurement: str,
        start: int,
        end: int,
        limit: int | None = None,
        newest_first: bool = False,
    ) -> list[Point]:
        """Complete points incl. tags, exactly as stored."""
        types = await self._field_types(measurement)
        order = "DESC" if newest_first else "ASC"
        suffix = f" LIMIT {int(limit)}" if limit else ""
        results = await self.query(
            f"SELECT * FROM {ident(measurement)} WHERE {self._range(start, end)}"
            f" GROUP BY * ORDER BY time {order}{suffix}"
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
        self, measurement: str, start: int, end: int
    ) -> AsyncIterator[list[Point]]:
        """All points of a range in portions, oldest first."""
        while start <= end:
            chunk = await self.points(measurement, start, end, CHUNK)
            if not chunk:
                return
            if len(chunk) == CHUNK:
                # Several series can share the last timestamp, fetch it as a whole
                last = chunk[-1].ts
                chunk = [point for point in chunk if point.ts < last]
                chunk += await self.points(measurement, last, last)
            yield chunk
            start = chunk[-1].ts + 1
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
        await self.query(
            f"DELETE FROM {ident(measurement)} WHERE {self._range(start, end)}",
            write=True,
        )


_CONFLICT = re.compile(r'input field "(.+?)" on measurement "(.+?)" is type (\w+)')


def conflict(message: str) -> tuple[str, str] | None:
    """Measurement and field of a refused type."""
    match = _CONFLICT.search(message)
    return (match[2], match[1]) if match else None
