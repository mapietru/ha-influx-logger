"""Write hourly values into the long-term statistics of Home Assistant.

Only the time before the first statistic is filled, what Home Assistant has
calculated itself stays as it is. Only the official commands are used, the
database of Home Assistant is never touched directly.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from itertools import pairwise
import logging
from statistics import median
import time
from typing import TYPE_CHECKING, Any

from .errors import NotPossible
from .ha import HomeAssistantError, NotConnected
from .hours import (
    HOUR_NS,
    Doubt,
    Joined,
    Mean,
    Means,
    Notice,
    Reading,
    both_ways,
    doubts,
    fill,
    join,
    without,
)
from .jobs import Job
from .journal import EXPORT, Entry
from .rules import FIELD_MAX, FIELD_MIN, FIELD_VALUE, SECOND
from .settings import InvalidSettings
from .sources import plain_number, utc_iso

if TYPE_CHECKING:
    from .care import Care
    from .service import Service

_LOGGER = logging.getLogger(__name__)

DAY_NS = 24 * HOUR_NS
# Hours for one command, Home Assistant does other things in between
BATCH = 1000
# How long Home Assistant may need for one command
SECONDS = 600
# More values are averaged by the database for the preview
EXACT = 300_000
# Both sides are compared in the first days of the statistic
COMPARE_DAYS = 10
# Without a backup of this age the user has to confirm one
BACKUP_HOURS = 24
# Points of a curve in the preview
CHART = 800
# Months as bars, more than that are shown as years
MONTHS = 24
SHOWN = 20
# Differences that are normal: both calculate in their own way
CLOSE = {True: 0.02, False: 0.1}
SCALES = {
    "Wh": ("energy", 1), "kWh": ("energy", 1e3), "MWh": ("energy", 1e6),
    "GWh": ("energy", 1e9),
    "W": ("power", 1), "kW": ("power", 1e3), "MW": ("power", 1e6),
    "mV": ("voltage", 1e-3), "V": ("voltage", 1),
    "mA": ("current", 1e-3), "A": ("current", 1),
    "mL": ("volume", 1e-3), "L": ("volume", 1), "m³": ("volume", 1e3),
    "mm": ("length", 1e-3), "cm": ("length", 1e-2), "m": ("length", 1),
    "km": ("length", 1e3),
    "Pa": ("pressure", 1), "hPa": ("pressure", 100), "mbar": ("pressure", 100),
    "kPa": ("pressure", 1e3), "bar": ("pressure", 1e5),
    "g": ("mass", 1), "kg": ("mass", 1e3),
}  # fmt: skip


def conversion(unit: str | None, wanted: str | None) -> tuple[float, float]:
    """Factor and offset from one unit to the other."""
    if unit == wanted:
        return 1.0, 0.0
    if (unit, wanted) == ("°C", "°F"):
        return 1.8, 32.0
    if (unit, wanted) == ("°F", "°C"):
        return 1 / 1.8, -32 / 1.8
    (kind, size), (other, by) = SCALES.get(unit, ("", 1)), SCALES.get(wanted, ("?", 1))
    if kind != other:
        raise NotPossible(
            f"Die Statistik in Home Assistant hat die Einheit {wanted or 'keine'}, die"
            f" Entität {unit or 'keine'}. Das lässt sich nicht umrechnen."
        )
    return size / by, 0.0


@dataclass(slots=True)
class _Target:
    """The statistic of one entity in Home Assistant."""

    entity_id: str
    meta: dict[str, Any]
    counter: bool
    # First hours, oldest first
    rows: list[dict[str, Any]]

    @property
    def unit(self) -> str | None:
        """Unit in which Home Assistant stores it."""
        return self.meta.get("statistics_unit_of_measurement")

    @property
    def first(self) -> int:
        """Begin of the first hour that exists already."""
        return int(self.rows[0]["start"]) * 1_000_000


@dataclass(slots=True)
class _Plan:
    target: _Target
    name: str
    # [begin of the hour, row without time]
    rows: list[tuple[int, dict[str, float]]]
    checks: list[dict[str, Any]]
    # All sums have to grow by this so that the oldest one is 0
    shift: float = 0.0
    joined: Joined | None = None
    estimated: bool = False
    largest: dict[str, Any] | None = None


def _when(ts: int) -> str:
    return time.strftime("%d.%m.%Y %H:%M", time.localtime(ts / SECOND))


def _short(number: float) -> str:
    if 0 < abs(number) < 0.01:
        return f"{number:.3g}".replace(".", ",")
    return f"{number:.3f}".rstrip("0").rstrip(".").replace(".", ",")


class Exports:
    """The job that hands values over to Home Assistant."""

    def __init__(self, service: Service, care: Care) -> None:
        self._service = service
        self._care = care

    async def _patiently(self, call: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        """Only a job waits, a preview tells at once what is wrong."""
        if self._care.working:
            return await self._care.patiently(call, *args)
        return await call(*args)

    # --- Home Assistant -----------------------------------------------------

    async def _ask(self, kind: str, **data: Any) -> Any:
        """A command that may be repeated, waits for a restart."""
        command = partial(self._service.ha.command, kind, **data)
        return await self._patiently(command)

    async def _stored(
        self,
        target: _Target,
        start: int,
        end: int,
        period: str = "hour",
    ) -> list[dict[str, Any]]:
        """Statistic in the unit in which it is stored."""
        unit_class = target.meta.get("unit_class")
        found = await self._ask(
            "recorder/statistics_during_period",
            start_time=utc_iso(start),
            end_time=utc_iso(end),
            statistic_ids=[target.entity_id],
            period=period,
            types=["state", "sum"] if target.counter else ["mean", "min", "max"],
            **({"units": {unit_class: target.unit}} if unit_class else {}),
        )
        return found.get(target.entity_id, [])

    async def _target(self, entity_id: str) -> _Target:
        self._service.require_known(entity_id)
        if self._service.is_copy(entity_id):
            raise NotPossible("Zu einer Kopie gibt es keine Statistik.")
        metas = await self._ask("recorder/list_statistic_ids")
        meta = next((x for x in metas if x["statistic_id"] == entity_id), None)
        if meta is None:
            raise NotPossible(
                "Home Assistant führt zu dieser Entität keine Langzeitstatistik. Die gibt"
                " es nur für Zahlen mit state_class."
            )
        counter = bool(meta.get("has_sum"))
        if not counter and meta.get("mean_type", 1) != 1:
            raise NotPossible("Richtungen in Grad gehen nicht, nur Messwerte und Zähler.")
        target = _Target(entity_id, meta, counter, [])
        # Found month by month, so that the answers stay small
        now = time.time_ns()
        months = await self._stored(target, 0, now, "month")
        if months:
            start = int(months[0]["start"]) * 1_000_000
            target.rows = await self._stored(
                target, start - 2 * DAY_NS, start + 33 * DAY_NS
            )
        target.rows = [
            x for x in target.rows if x.get("sum" if counter else "mean") is not None
        ]
        if not target.rows:
            raise NotPossible(
                "Home Assistant hat noch keine Stunde gespeichert. Bitte nach der"
                " nächsten vollen Stunde noch einmal versuchen."
            )
        return target

    async def _backup(self) -> dict[str, Any]:
        """The newest backup that contains the database."""
        newest = 0.0
        try:
            found = await self._service.ha.command("backup/info")
            for backup in found.get("backups", []):
                if backup.get("database_included"):
                    at = datetime.fromisoformat(str(backup["date"])).timestamp()
                    newest = max(newest, at)
        except (HomeAssistantError, ValueError, KeyError) as err:
            _LOGGER.info("Backups of Home Assistant are unknown: %s", err)
        fresh = time.time() - newest < BACKUP_HOURS * 3600
        return {"at": newest, "fresh": fresh}

    async def _can_clear(self) -> None:
        """Only with a time range there is an undo. Without names nothing happens."""
        try:
            await self._ask(
                "recorder/clear_statistics",
                statistic_ids=[],
                start_time=utc_iso(0),
                end_time=utc_iso(HOUR_NS),
            )
        except NotConnected:
            raise
        except HomeAssistantError as err:
            raise NotPossible(
                "Dieses Home Assistant kann Statistik nicht für einen Zeitraum löschen,"
                " damit gäbe es kein Rückgängig. Bitte zuerst aktualisieren."
            ) from err

    # --- values ---------------------------------------------------------------

    async def _means(
        self, name: str, start: int, end: int, exact: bool, job: Job | None = None
    ) -> dict[int, Mean]:
        influx = self._service.influx
        if exact:
            found = Means(end)
            async for points in influx.iter_points(name, start, end - 1):
                found.add(points)
                if job:
                    self._care.check()
                    job.done += len(points)
            return found.take()
        types = await influx.fields(name)
        low = f'min("{FIELD_MIN}")' if FIELD_MIN in types else 'min("value")'
        high = f'max("{FIELD_MAX}")' if FIELD_MAX in types else 'max("value")'
        what = f'mean("value"),min("value"),max("value"),{low},{high}'
        rows = await self._patiently(influx.hourly, name, what, start, end - 1)
        return fill(
            {
                ts: (
                    mean,
                    min(a, a if c is None else c),
                    max(b, b if d is None else d),
                )
                for ts, mean, a, b, c, d in rows
                if mean is not None
            }
        )

    async def _readings(self, name: str, start: int, end: int) -> list[Reading]:
        """Reading at the end of each hour."""
        # A reading exactly at the full hour belongs to the one that is over
        rows = await self._patiently(
            self._service.influx.hourly, name, 'last("value")', start, end, 1
        )
        return [(ts, number) for ts, x in rows if (number := plain_number(x)) is not None]

    async def _wrong(
        self, name: str, readings: list[Reading], attributes: dict[str, Any]
    ) -> list[Doubt]:
        """Wrong readings, a meter that starts anew every day has none."""
        if "last_reset" in attributes:
            return []
        result = []
        for doubt in doubts(readings):
            part = [x for _, x in readings[doubt.first : doubt.after]]
            before, after = readings[doubt.first - 1][1], readings[doubt.after][1]
            rise = max(part) - before if max(part) > after else after - min(part)
            largest = await self._patiently(
                self._service.influx.largest_rise,
                name,
                FIELD_VALUE,
                readings[doubt.first - 1][0],
                readings[doubt.after][0] + HOUR_NS,
            )
            if largest >= 0.8 * rise:
                result.append(doubt)
        return result

    async def _compare(
        self, target: _Target, name: str, checks: list[dict[str, Any]]
    ) -> tuple[float, float]:
        """Factor and offset for the unit, checked in hours that both have."""
        unit = self._service.state_of(target.entity_id).get("attributes", {})
        factor, offset = conversion(
            unit.get("unit_of_measurement", target.unit), target.unit
        )
        start, end = target.first, target.first + COMPARE_DAYS * DAY_NS
        end = min(end, time.time_ns())
        row: dict[str, Any] = {"text": "Vergleich mit Home Assistant"}
        checks.append(row)
        ours: dict[int, float]
        if target.counter:
            ours = dict(await self._readings(name, start, end))
        else:
            count = await self._service.influx.count(name, [FIELD_VALUE], start, end)
            found = await self._means(name, start, end, count <= EXACT)
            ours = {ts: mean for ts, (mean, _, _) in found.items()}
        key = "state" if target.counter else "mean"
        # The first hour is not complete, and neither is the newest one
        pairs = [
            (ours[ts], float(x[key]))
            for x in target.rows[1:]
            if (ts := int(x["start"]) * 1_000_000) in ours
            and x.get(key) is not None
            and ts + HOUR_NS < end
        ]
        size = max((abs(b) for _, b in pairs), default=0.0)
        # Everything fits to 0
        pairs = [(a, b) for a, b in pairs if abs(b) > 0.01 * size]
        if len(pairs) < 3:
            row["ok"] = None
            row["detail"] = "zu wenige gemeinsame Stunden, bitte die Kurve ansehen"
            return factor, offset
        room = median(abs(b) for _, b in pairs)
        if not target.counter:
            room = max(room, max(b for _, b in pairs) - min(b for _, b in pairs))
        for by in (1.0, 1000.0, 0.001):
            off = median(abs(a * factor * by + offset - b) for a, b in pairs)
            if off <= CLOSE[target.counter] * room:
                row["ok"] = True
                share = f"{100 * off / room:.1f}".replace(".", ",")
                row["detail"] = f"{len(pairs)} Stunden, Abweichung {share} %"
                factor *= by
                if (factor, offset) != (1.0, 0.0):
                    checks.append(
                        {
                            "text": f"Umgerechnet in {target.unit}",
                            "ok": True,
                            "detail": f"Faktor {_short(factor)}"
                            + (f", Offset {_short(offset)}" if offset else ""),
                        }
                    )
                return factor, offset
        row["ok"] = False
        row["detail"] = (
            "Beide zeigen in denselben Stunden Verschiedenes, zum Beispiel"
            f" {_short(pairs[-1][0])} in InfluxDB und {_short(pairs[-1][1])} in Home"
            " Assistant"
        )
        return factor, offset

    def _since(self, data: dict[str, Any]) -> int:
        days = int(data.get("days") or 0)
        if days < 0:
            raise InvalidSettings("Diesen Zeitraum gibt es nicht.")
        since = time.time_ns() - days * DAY_NS if days else 0
        return since // HOUR_NS * HOUR_NS

    async def _plan(self, data: dict[str, Any], job: Job | None = None) -> _Plan:
        entity_id = str(data["entity"])
        target = await self._target(entity_id)
        influx, name = self._service.influx, self._service.settings.measurement(entity_id)
        if (await influx.fields(name)).get(FIELD_VALUE) not in ("float", "integer"):
            raise NotPossible("In InfluxDB stehen zu dieser Entität keine Zahlen.")
        start, end = self._since(data), target.first
        checks: list[dict[str, Any]] = [
            {
                "text": "Statistik in Home Assistant beginnt",
                "detail": _when(end),
                "ok": True,
            }
        ]
        plan = _Plan(target, name, [], checks)
        factor, offset = await self._compare(target, name, checks)
        count = await influx.count(name, [FIELD_VALUE], start, end - 1)
        if not count:
            return plan
        if job:
            job.total = count
        if target.counter:
            await self._plan_counter(plan, data, start, factor)
        else:
            plan.estimated = job is None and count > EXACT
            found = await self._means(name, start, end, not plan.estimated, job)
            plan.rows = [
                (
                    ts,
                    dict(
                        zip(
                            ("min", "mean", "max"),
                            sorted(x * factor + offset for x in (low, mean, high)),
                            strict=True,
                        )
                    ),
                )
                for ts, (mean, low, high) in found.items()
                if ts < end
            ]
        if plan.rows:
            self._check_gaps(plan)
        return plan

    async def _plan_counter(
        self, plan: _Plan, data: dict[str, Any], start: int, factor: float
    ) -> None:
        target = plan.target
        attributes = self._service.state_of(target.entity_id).get("attributes", {})
        limit = data.get("limit")
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit <= 0
        ):
            raise InvalidSettings("Der größte Zuwachs muss über 0 liegen.")
        raw = await self._readings(plan.name, start, target.first)
        raw = [x for x in raw if x[0] < target.first]
        if not raw:
            return
        # The first hour of Home Assistant closes the gap
        state = plain_number(target.rows[0].get("state"))
        total = float(target.rows[0]["sum"])
        raw.append((target.first, raw[-1][1] if state is None else state / factor))
        wrong = await self._wrong(plan.name, raw, attributes)
        readings = [(ts, x * factor) for ts, x in without(raw, wrong)]
        both = attributes.get("state_class") == "total" and both_ways(readings)
        joined = plan.joined = join(readings, limit, both)
        plan.shift = joined.sums[-1] - total
        plan.rows = [
            (ts, {"state": x, "sum": total_ - plan.shift})
            for (ts, x), total_ in zip(readings[:-1], joined.sums[:-1], strict=True)
        ]
        unit = target.unit or ""

        def tell(text: str, found: list[Notice], ok: bool | None) -> None:
            if found:
                plan.checks.append(
                    {
                        "text": text,
                        "ok": ok,
                        "detail": ", ".join(
                            f"{_when(x.ts)} ({_short(x.before)} → {_short(x.after)})"
                            for x in found[:3]
                        )
                        + (f" und {len(found) - 3} weitere" if len(found) > 3 else ""),
                    }
                )

        gone = [
            Notice(
                raw[x.first][0], raw[x.first - 1][1] * factor, raw[x.first][1] * factor
            )
            for x in wrong
        ]
        tell("Falsche Werte ausgelassen", gone, None)
        often = len(joined.resets) > 12
        tell(
            "Zähler beginnt regelmäßig neu, ohne Sprung weitergezählt"
            if often
            else "Zähler beginnt neu, ohne Sprung weitergezählt",
            joined.resets,
            True if often else None,
        )
        tell("Über dem größten Zuwachs, nicht gezählt", joined.jumps, None)
        if x := joined.largest:
            i = next(i for i, (ts, _) in enumerate(readings) if ts == x.ts)
            hours = (x.ts - readings[i - 1][0]) / HOUR_NS
            each = (joined.sums[i] - joined.sums[i - 1]) / max(1.0, hours)
            odd = limit is None and each > 10 * joined.usual > 0
            plan.checks.append(
                {
                    "text": "Größter Zuwachs in einer Stunde",
                    "ok": None if odd else True,
                    "detail": f"{_short(each)} {unit} am {_when(x.ts)}"
                    + (", sehr viel mehr als sonst" if odd else ""),
                }
            )
            if odd:
                plan.largest = {"limit": float(f"{3 * joined.usual:.2g}")}

    def _check_gaps(self, plan: _Plan) -> None:
        """Consumption of a pause ends up in the hour after it."""
        times = [ts for ts, _ in plan.rows] + [plan.target.first]
        gaps = [(b - a, a) for a, b in pairwise(times) if b - a > DAY_NS]
        if gaps:
            length, at = max(gaps)
            plan.checks.append(
                {
                    "text": "Lücken über einem Tag",
                    "ok": None,
                    "detail": f"{len(gaps)}, die längste ab {_when(at)[:10]} mit"
                    f" {length / DAY_NS:.0f} Tagen."
                    + (
                        " Ihr Verbrauch steht in der Stunde danach."
                        if plan.target.counter
                        else " Sie bleiben leer."
                    ),
                }
            )

    # --- preview ----------------------------------------------------------------

    async def preview(self, data: dict[str, Any]) -> dict[str, Any]:
        """Curve, checks and amounts, nothing is written."""
        await self._can_clear()
        plan = await self._plan(data)
        target, rows = plan.target, plan.rows
        days = await self._stored(target, target.first, time.time_ns(), "day")
        key = "sum" if target.counter else "mean"
        step = max(1, len(rows) // CHART)
        new = [(ts, x[key] + plan.shift) for ts, x in rows[::step]]
        if rows and target.counter:
            # Both lines meet where Home Assistant takes over
            new.append((target.first, float(target.rows[0]["sum"]) + plan.shift))
        # A sum is the one at the end of the day
        at, now = "end" if target.counter else "start", time.time_ns()
        old = [
            (min(int(x[at]) * 1_000_000, now), float(x[key]) + plan.shift)
            for x in days
            if x.get(key) is not None
        ]
        if target.counter and old:
            old = [(target.first, float(target.rows[0]["sum"]) + plan.shift), *old]
        begin = rows[0][0] if rows else target.first
        return {
            "count": len(rows),
            "estimated": plan.estimated,
            "counter": target.counter,
            "unit": target.unit,
            "checks": plan.checks,
            "fits": all(x["ok"] is not False for x in plan.checks),
            "limit_hint": plan.largest["limit"] if plan.largest else None,
            "sums": self._sums(plan) if target.counter else [],
            "backup": await self._backup(),
            "first": target.first // 1_000_000,
            "from": begin // 1_000_000,
            "to": time.time_ns() // 1_000_000,
            "charts": self._care.charts(
                [
                    {"name": "Kommt dazu", "points": new},
                    {"name": "Home Assistant", "points": old},
                ]
            ),
        }

    @staticmethod
    def _sums(plan: _Plan) -> list[dict[str, Any]]:
        """Consumption per month or year, to compare it with own notes."""

        def group(pattern: str) -> dict[str, float]:
            result: dict[str, float] = {}
            before = plan.rows[0][1]["sum"] if plan.rows else 0.0
            for ts, row in plan.rows:
                key = time.strftime(pattern, time.localtime(ts / SECOND))
                result[key] = result.get(key, 0.0) + row["sum"] - before
                before = row["sum"]
            return result

        months = group("%m.%Y")
        found = months if len(months) <= MONTHS else group("%Y")
        return [{"name": name, "count": round(x, 3)} for name, x in found.items()]

    # --- writing ------------------------------------------------------------------

    async def _until(self, check: Callable[[], Any], what: str) -> None:
        """Home Assistant works off a queue, nobody tells when it is done."""
        end = time.monotonic() + SECONDS
        pause = 0.1
        while not await check():
            if time.monotonic() > end:
                raise NotPossible(f"Home Assistant ist zu langsam: {what}.")
            await asyncio.sleep(pause)
            pause = min(2.0, pause * 1.5)

    async def _first_sum(self, target: _Target) -> float | None:
        rows = await self._stored(target, target.first, target.first + HOUR_NS)
        return float(rows[0]["sum"]) if rows and rows[0].get("sum") is not None else None

    async def _move_sums(self, target: _Target, start: int, wanted: float) -> None:
        """Shift all sums from a time on, until the first old one is as wanted.

        The command must not be given twice, so the present sum decides.
        """
        room = 1e-6 * max(1.0, abs(wanted))

        async def done() -> bool:
            present = await self._first_sum(target)
            return present is None or abs(present - wanted) <= room

        if await done():
            return
        present = await self._first_sum(target)
        try:
            await self._service.ha.command(
                "recorder/adjust_sum_statistics",
                statistic_id=target.entity_id,
                start_time=utc_iso(start),
                adjustment=wanted - present,
                adjustment_unit_of_measurement=target.unit,
            )
        except NotConnected as err:
            # Maybe it arrived. If not, the check below finds out
            _LOGGER.warning("No answer about the sums: %s", err)
        await self._until(done, "Summen verschieben")

    async def run(self, job: Job, data: dict[str, Any]) -> str:
        """Hand over the hours, newest first, so that a half job fits as well."""
        if not (data.get("backup") or (await self._backup())["fresh"]):
            raise NotPossible("Bitte zuerst ein Backup von Home Assistant anlegen.")
        await self._can_clear()
        job.step = "Stunden berechnen"
        plan = await self._plan(data, job)
        target, rows = plan.target, plan.rows
        if not all(x["ok"] is not False for x in plan.checks):
            raise NotPossible("Die Werte passen nicht zu denen in Home Assistant.")
        if not rows:
            return "Es gibt keine älteren Werte für die Statistik."
        job.step, job.unit = "An Home Assistant übergeben", "Stunden"
        job.done, job.total = 0, len(rows)
        copy = self._service.journal.begin(
            plan.name,
            EXPORT,
            note="HA-Statistik",
            statistic={
                "id": target.entity_id,
                "first": target.first,
                "sum": target.rows[0].get("sum") if target.counter else None,
            },
        )
        entry = copy.entry
        copy.span(rows[0][0], rows[-1][0])
        entry.count = len(rows)
        copy.register()
        error: BaseException | None = None
        try:
            await self._write(target, rows, job)
            if target.counter:
                # The oldest sum counts as consumption, so it has to be 0
                job.step = "Summen anpassen"
                before = float(target.rows[0]["sum"])
                await self._move_sums(target, rows[0][0], before + plan.shift)
        except BaseException as err:
            error = err
            raise
        finally:
            await self._care.finish(copy, error)
        job.entry = entry.id
        return (
            f"{len(rows):,} Stunden".replace(",", ".")
            + f" ab {_when(rows[0][0])[:10]} in die Statistik geschrieben."
        )

    async def _write(
        self, target: _Target, rows: list[tuple[int, dict[str, float]]], job: Job
    ) -> None:
        meta = target.meta
        metadata = {
            "has_sum": target.counter,
            "mean_type": meta.get("mean_type", 0 if target.counter else 1),
            "name": meta.get("name"),
            "source": "recorder",
            "statistic_id": target.entity_id,
            "unit_class": meta.get("unit_class"),
            "unit_of_measurement": target.unit,
        }
        for i in range(len(rows), 0, -BATCH):
            self._care.check()
            part = rows[max(0, i - BATCH) : i]
            await self._ask(
                "recorder/import_statistics",
                metadata=metadata,
                stats=[{"start": utc_iso(ts), **row} for ts, row in part],
            )

            async def there(part: list[Any] = part) -> bool:
                found = await self._stored(target, part[0][0], part[-1][0] + HOUR_NS)
                return len(found) >= len(part)

            await self._until(there, "Stunden speichern")
            job.done += len(part)

    async def take_back(self, entry: Entry) -> int:
        """Remove the hours again and put the sums back."""
        entity_id = entry.statistic["id"]
        first = int(entry.statistic["first"])
        metas = await self._ask("recorder/list_statistic_ids")
        meta = next((x for x in metas if x["statistic_id"] == entity_id), None)
        if meta is None:
            # The statistic does not exist any more
            self._service.journal.remove(entry.id)
            return 0
        before = entry.statistic["sum"]
        target = _Target(entity_id, meta, before is not None, [{"start": first // 10**6}])
        await self._ask(
            "recorder/clear_statistics",
            statistic_ids=[entity_id],
            start_time=utc_iso(entry.start),
            end_time=utc_iso(first),
        )

        async def gone() -> bool:
            return not await self._stored(target, entry.start, first)

        await self._until(gone, "Stunden löschen")
        if before is not None:
            await self._move_sums(target, first, float(before))
        self._service.journal.remove(entry.id)
        return entry.count
