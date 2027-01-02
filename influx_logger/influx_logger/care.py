"""Jobs that change stored values: take over, condense, correct, delete.

All of them work the same way: a preview, then a queue with one job at a time, a
copy of everything that is changed, and undo from the log.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from itertools import chain, islice
import logging
from pathlib import Path
import shutil
from statistics import median
import time
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .condense import CARRY_NS, DISTANCES, SLOTS, Condenser, Thinner
from .copies import Copies
from .errors import NotPossible
from .export import Exports
from .fill import TOLERANCE_NS, Filler, field_names
from .guard import is_counter
from .ha import HomeAssistantError, NotConnected, to_ns
from .influx_v1 import InfluxError, InfluxUnreachable, InfluxV1, ident
from .influx_v1 import text as quoted
from .jobs import CANCELLED, FAILED, Job, Queue
from .journal import EXPORT, Entry, JournalWriter
from .lineproto import Point, single_line, to_line
from .rules import (
    FIELD_BOOL,
    FIELD_CORRECTED,
    FIELD_MAX,
    FIELD_MIN,
    FIELD_STATE,
    FIELD_VALUE,
    NO_VALUE_STATES,
    SECOND,
    STORE_BOOL,
    STORE_TIME,
    StateNumbers,
    add_attributes,
    build_tags,
    entity_kind,
    pair_number,
    unix_time,
)
from .settings import InvalidSettings, clean_numbers
from .sources import (
    HOUR_NS,
    CsvFile,
    DatabaseSource,
    Fields,
    MemorySource,
    Range,
    Row,
    SourceError,
    plain_number,
    statistics_rows,
    utc_iso,
)
from .steps import MOST_STATES, REPEATS, Gap, Stepper, find_outages

if TYPE_CHECKING:
    from .service import Service

_LOGGER = logging.getLogger(__name__)

DAY_NS = 24 * HOUR_NS
# Points that are read for the preview of missing attributes
FILL_SAMPLE = 50_000
# Lengths of the chart in the preview of condensing in seconds, slots it should
# show, points that are read for it, steps of the band
VIEWS = (600, 3600, 21_600, 86_400, 604_800)
VIEW_SLOTS = 60
VIEW_POINTS = 50_000
VIEW_BAND = 800
MIN_VIEW = 60 * SECOND
WEEK_NS = 7 * DAY_NS
MAIN = (FIELD_VALUE, FIELD_BOOL, FIELD_STATE)
BATCH = 5000
# How long a job waits for a database that is away
PATIENCE = (2, 5, 10, 30, 60, 60, 120, 120)
# Never fill the disk of Home Assistant with copies
SPACE_LEFT = 500_000_000
BYTES_PER_POINT = 25
# Without a value for so many hours a stored history has a gap
GAP_HOURS = 3
OVERLAP_DAYS = 30
OUTLIER_LIMIT = 1000
# An outlier is over after this time, otherwise the value has really changed
SPIKE_NS = 600 * SECOND
UPLOAD_LIMIT = 500_000_000
# Condensing by rule: at night, in whole weeks (younger values day by day)
RULE_HOURS = range(2, 6)
RULES_TITLE = "Verdichten nach Regel"
FACTORS = (1000, 100, 60, 3.6, 10)
# Values that are read to estimate how many equal ones can go
SAMPLE = 5000
SAMPLES_AT = (0.1, 0.5, 0.95)
# Different texts that can get a number at once
TEXTS = 100
# Slots of a comparison, a value counts until the next one but not for ever
COMPARE_SLOTS = 500
# More short slots than this are estimated in a preview, counting takes too long
MOST_SLOTS = 2_000_000
PROBES = 12
COMPARE_CARRY_NS = 24 * HOUR_NS
# Points that are read to count missing steps, for one entity and for each of all
STEP_SAMPLE = 200_000
STEP_SAMPLE_EACH = 20_000
# Previews search for outages again after this time
OUTAGES_SECONDS = 60


def best_fit(pairs: list[tuple[float, float]]) -> dict[str, float] | None:
    """Factor and offset that turn the second value into the first one.

    None if there is nothing to improve or the curves are not related.
    """
    if len(pairs) < 10:
        return None
    middle_a = sum(a for a, _ in pairs) / len(pairs)
    middle_b = sum(b for _, b in pairs) / len(pairs)
    spread = sum((b - middle_b) ** 2 for _, b in pairs)
    both = sum((a - middle_a) * (b - middle_b) for a, b in pairs)
    total = sum((a - middle_a) ** 2 for a, _ in pairs)
    if spread <= 0 or total <= 0 or both * both < 0.5 * spread * total:
        return None

    def off(factor: float, offset: float) -> float:
        return sum(abs(a - b * factor - offset) for a, b in pairs) / len(pairs)

    factor = both / spread
    exact = (factor, middle_a - factor * middle_b)
    best = off(*exact)
    size = sum(abs(a - middle_a) for a, _ in pairs) / len(pairs)
    # A simple pair that is nearly as good is most likely the real one
    simple = [(1.0, middle_a - middle_b)]
    simple += [(float(f), 0.0) for x in FACTORS for f in (x, 1 / x)]
    simple += [(sum(a * b for a, b in pairs) / sum(b * b for _, b in pairs), 0.0)]
    chosen = min(simple, key=lambda x: off(*x))
    if off(*chosen) > max(best * 1.1, 0.002 * size):
        chosen = exact
    now, then = off(1, 0), off(*chosen)
    if now <= 0.005 * size or then > 0.8 * now:
        return None
    return {
        "factor": float(f"{chosen[0]:.6g}"),
        "offset": float(f"{chosen[1]:.6g}"),
        "off": then,
    }


@dataclass(frozen=True, slots=True)
class _Filling:
    """What belongs to the job for missing attributes."""

    filler: Filler
    name: str
    names: list[str]
    start: int
    end: int
    note: str


@dataclass(frozen=True, slots=True)
class _Condensing:
    """What to condense and how."""

    entities: list[str]
    days: int
    # Length of a slot, or longest distance between equal values
    seconds: int
    end: int
    # Leave out equal values instead of calculating means
    equal: bool

    @property
    def note(self) -> str:
        """Text for the log."""
        length = _length(self.seconds)
        return f"gleiche Werte, Abstand {length}" if self.equal else f"auf {length}"


@dataclass(frozen=True, slots=True)
class _Stepping:
    """Where to add steps."""

    entities: list[str]
    # Distance of repeated values, 0 for none
    seconds: int
    end: int

    @property
    def note(self) -> str:
        """Text for the log."""
        return f"Wiederholung alle {_length(self.seconds)}" if self.seconds else ""


class Cancelled(Exception):
    """The user has stopped the job."""


def _day(ts: int) -> str:
    return time.strftime("%d.%m.%Y", time.localtime(ts / SECOND))


def _amount(count: int) -> str:
    return "1 Wert" if count == 1 else f"{count:,} Werte".replace(",", ".")


def _amount_of(count: int) -> str:
    return "1 Wert" if count == 1 else _amount(count) + "n"


def _shrunk(before: int, after: int) -> str:
    return f"Aus {_amount_of(before)} wurden " + f"{after:,}.".replace(",", ".")


def _length(seconds: int) -> str:
    for size, unit in ((86_400, "Tag"), (3600, "h"), (60, "min")):
        if seconds % size == 0:
            return f"{seconds // size} {unit}"
    return f"{seconds} s"


def _band(points: list[Point], start: int, end: int) -> list[tuple[int, float, float]]:
    """Minimum and maximum of condensed points, [ms, low, high], a few hundred."""
    width = max(1, (end - start) // VIEW_BAND)
    found: dict[int, tuple[int, float, float]] = {}
    for point in points:
        if (value := plain_number(point.fields.get(FIELD_VALUE))) is None:
            continue
        low = float(point.fields.get(FIELD_MIN, value))
        high = float(point.fields.get(FIELD_MAX, value))
        key = (point.ts - start) // width
        if key in found:
            ts, a, b = found[key]
            found[key] = ts, min(a, low), max(b, high)
        else:
            found[key] = point.ts // 1_000_000, low, high
    return list(found.values())


def _integer(data: dict[str, Any], key: str) -> int:
    return int(data[key])


def _decimal(data: dict[str, Any], key: str, default: float | None) -> float | None:
    value = data.get(key)
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidSettings("Bitte eine Zahl eingeben.")
    if not abs(value) < 1e15:
        raise InvalidSettings("Die Zahl ist zu groß.")
    return float(value)


def waits(job: Job | None, server: str) -> None:
    """Show what a job is waiting for."""
    if job:
        job.waits = server


class Care:
    """Runs the jobs."""

    def __init__(self, service: Service, data: Path) -> None:
        self._service = service
        self._data = data
        # Sent CSV files by their id, a waiting job can still need an older one
        self._uploads: dict[str, Path] = {}
        for path in data.glob("upload*.csv"):
            path.unlink(missing_ok=True)
        self._csv: tuple[tuple[Any, ...], CsvFile, MemorySource] | None = None
        self.queue = Queue(data / "jobs.json", self._work, service.spawn)
        self.copies = Copies(service, self)
        self.exports = Exports(service, self)
        self._rules_day = ""
        # The task in which the jobs run
        self._worker: asyncio.Task[Any] | None = None
        # Database, range, when it was searched, result
        self._outages: tuple[list[str], int, int, float, list[Gap] | None] | None = None

    @property
    def _influx(self) -> InfluxV1:
        return self._service.influx

    @property
    def job(self) -> Job | None:
        """The present or the last job."""
        return self.queue.current

    @property
    def running(self) -> bool:
        """Is a job at work?"""
        return self.queue.running

    @property
    def working(self) -> bool:
        """Is this called by the present job, and not by a preview beside it?"""
        return self._worker is not None and asyncio.current_task() is self._worker

    def status(self) -> dict[str, Any] | None:
        """The present or the last job."""
        return asdict(self.job) if self.job else None

    def list(self) -> dict[str, Any]:
        """Everything for the list of jobs."""
        return {
            "job": self.status(),
            "jobs": [
                # The clock of the browser can be different
                asdict(job) | {"took": (job.ended or time.time()) - job.started}
                for job in self.queue.jobs
            ],
            "background": self._service.background(),
            "planned": self._planned(),
        }

    def _planned(self) -> dict[str, Any] | None:
        """The next condensing by rule."""
        if not (rules := self.condense_rules()):
            return None
        now = time.localtime()
        over = now.tm_hour >= RULE_HOURS.stop
        done = time.strftime("%Y-%m-%d", now) == self._rules_day
        day = now.tm_mday + (1 if over or done else 0)
        at = time.mktime((now.tm_year, now.tm_mon, day, RULE_HOURS.start, 0, 0, 0, 0, -1))
        return {"title": RULES_TITLE, "at": at, "count": len(rules)}

    # --- frame ------------------------------------------------------------

    async def preview(self, data: dict[str, Any]) -> dict[str, Any]:
        """What a job would do, nothing is changed."""
        previews: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {
            "import": self._preview_import,
            "condense": self._preview_condense,
            "outliers": self._preview_outliers,
            "change": self._preview_change,
            "drop": self._preview_drop,
            "map": self._preview_map,
            "steps": self._preview_steps,
            EXPORT: self.exports.preview,
            "copy": self.copies.preview,
        }
        return await previews[data["kind"]](data)

    async def start(self, data: dict[str, Any]) -> dict[str, Any]:
        """Start a job in the background, it waits for the ones before."""
        titles = {
            "import": "Daten übernehmen",
            "condense": "Werte verdichten",
            "outliers": "Ausreißer entfernen",
            "change": "Werte ändern",
            "drop": "Messreihen löschen",
            "map": "Zahlen zu Texten",
            "steps": "Stufen ergänzen",
            EXPORT: "In HA-Statistik schreiben",
            "copy": "Messreihe kopieren",
            "undo": "Rückgängig machen",
            "rules": RULES_TITLE,
        }
        kind = data["kind"]
        return asdict(self.queue.add(Job(kind, titles[kind], self._target(data)), data))

    def _target(self, data: dict[str, Any]) -> str:
        """What a job is about, for the list."""
        if names := [str(name) for name in data.get("names") or ()]:
            return names[0] if len(names) == 1 else f"{len(names)} Messreihen"
        if data["kind"] == "undo":
            entries = self._service.journal.related(str(data["id"]))
            owners = {x.measurement: key for key, x in self._service.loggers.items()}
            names = [
                self._service.name(owners.get(entry.measurement, entry.measurement))
                for entry in entries
            ]
            return names[0] if len(names) == 1 else f"{len(names)} Messreihen"
        if entity_id := str(data.get("entity") or ""):
            return self._service.name(entity_id)
        if data["kind"] == "copy":
            return str(data.get("measurement") or "")
        if data["kind"] == "steps":
            return "Alle festen Zustände"
        return "Alle aufgezeichneten" if data["kind"] == "condense" else ""

    def cancel(self, job_id: str | None = None) -> None:
        """Stop the present job and undo what it did, or strike out a waiting one."""
        self.queue.cancel(job_id)

    async def _work(self, job: Job, data: dict[str, Any]) -> None:
        runs = {
            "import": self._run_import,
            "condense": self._run_condense,
            "outliers": self._run_outliers,
            "change": self._run_change,
            "drop": self._run_drop,
            "map": self._run_map,
            "steps": self._run_steps,
            EXPORT: self.exports.run,
            "copy": self.copies.run,
            "undo": self._run_undo,
            "rules": self._run_rules,
        }
        self._worker = asyncio.current_task()
        try:
            async with self._service.edit_lock:
                job.text = await runs[job.kind](job, data)
            job.state = "done"
        except Cancelled:
            job.state = CANCELLED
            job.text = "Abgebrochen, alles ist wie vorher."
        except asyncio.CancelledError:
            job.state, job.error = FAILED, "Die App wurde währenddessen beendet."
            self.queue.save()
            raise
        except (NotPossible, InvalidSettings) as err:
            job.state, job.error = FAILED, str(err)
        except InfluxError as err:
            job.state, job.error = FAILED, f"InfluxDB: {err}"
        except HomeAssistantError as err:
            job.state, job.error = FAILED, f"Home Assistant: {err}"
        except Exception as err:
            _LOGGER.exception("%s failed", job.title)
            job.state, job.error = FAILED, f"Unerwarteter Fehler: {err}"
        if job.kind == "rules" and job.state == "done" and not job.entry:
            # One line for all the nights without anything to do
            for old in self.queue.jobs:
                if old.kind == "rules" and old is not job and not old.entry:
                    self.queue.forget(old)
        self._service.values_changed()

    def check(self) -> None:
        """Stop here if the user wants it."""
        if self.queue.cancelled:
            raise Cancelled

    async def patiently(self, call: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        """Wait for a server instead of giving up in the middle of a job."""
        job = self.job if self.working else None
        try:
            for delay in PATIENCE:
                try:
                    return await call(*args)
                except InfluxUnreachable as err:
                    waits(job, "InfluxDB")
                    _LOGGER.warning("Job waits for InfluxDB: %s", err)
                except NotConnected as err:
                    waits(job, "Home Assistant")
                    _LOGGER.warning("Job waits for Home Assistant: %s", err)
                await asyncio.sleep(delay)
            return await call(*args)
        finally:
            waits(job, "")

    async def _write(self, points: list[Point]) -> None:
        self._influx.touch_points(points)
        for i in range(0, len(points), BATCH):
            lines = [to_line(point) for point in points[i : i + BATCH]]
            await self.patiently(self._influx.write, lines)

    @staticmethod
    def amount(count: int) -> str:
        """Number of values as text."""
        return _amount(count)

    def _space(self, expected: int = 0) -> None:
        free = shutil.disk_usage(self._data).free
        if free - expected < SPACE_LEFT:
            raise NotPossible(
                "Für die Sicherung ist auf dem Datenträger von Home Assistant zu wenig"
                f" Platz (frei: {free // 1_000_000} MB)."
            )

    async def finish(self, copy: JournalWriter, error: BaseException | None) -> None:
        """After an error everything is put back at once."""
        entry = copy.commit()
        if error is None:
            return
        if isinstance(error, asyncio.CancelledError):
            # The app is being stopped, the log offers to undo the half job
            self._service.journal.mark_interrupted(entry)
            return
        self._service.journal.mark_interrupted(entry)
        await self.restore(entry)

    async def restore(self, entry: Entry, job: Job | None = None) -> int:
        """Put back what an entry of the log has saved."""
        journal, influx = self._service.journal, self._influx
        if entry.action == EXPORT:
            return await self.exports.take_back(entry)
        if entry.tag:
            await self.patiently(influx.delete_tagged, entry.measurement, entry.tag)
        for start, end in entry.ranges:
            await self.patiently(influx.delete_range, entry.measurement, start, end)
        count = 0
        batches = journal.batches(entry)
        while batch := await asyncio.to_thread(next, batches, None):
            await self._write(batch)
            count += len(batch)
            if job:
                job.done += len(batch)
        journal.remove(entry.id)
        if entry.action == "drop":
            self.copies.restored(entry.measurement)
        return entry.count if entry.tag or entry.action == "steps" else count

    async def _run_undo(self, job: Job, data: dict[str, Any]) -> str:
        journal = self._service.journal
        entries = journal.related(str(data["id"]))
        if not entries:
            raise NotPossible("Dieser Eingriff lässt sich nicht mehr zurücknehmen.")
        own = {entry.id for entry in entries}
        for entry in entries:
            if (other := journal.blocked_by(entry)) and other.id not in own:
                raise NotPossible(
                    f"Bei {entry.measurement} gab es danach noch einen Eingriff."
                    " Bitte zuerst den neueren zurücknehmen."
                )
        job.total = sum(entry.count for entry in entries)
        count = 0
        for entry in entries:
            if entry.whole:
                count += await self.restore(entry, job)
            else:
                count += await self._service.restore(entry)
        return f"{_amount(count)} zurückgenommen."

    # --- entities ---------------------------------------------------------

    def _attributes(self, entity_id: str) -> dict[str, Any]:
        return self._service.state_of(entity_id).get("attributes", {})

    def _is_total(self, entity_id: str) -> bool:
        """Counters keep their last reading, everything else gets a mean."""
        attributes = self._attributes(entity_id)
        return attributes.get("state_class") in (
            "total",
            "total_increasing",
        ) or is_counter(attributes, self._service.settings.rules(entity_id))

    def is_number(self, entity_id: str) -> bool:
        """Does it have measured values or a reading, and no texts?"""
        state = self._service.state_of(entity_id).get("state", "")
        attributes = self._attributes(entity_id)
        if state in NO_VALUE_STATES:
            return "unit_of_measurement" in attributes or "state_class" in attributes
        domain = self._service.origin(entity_id).partition(".")[0]
        return entity_kind(state, domain, attributes) == "number"

    # --- take over --------------------------------------------------------

    def receive(self, upload: str, content: bytes, first: bool) -> dict[str, Any]:
        """A part of a CSV file."""
        if first:
            needed = {data.get("upload") for data in self.queue.requests()}
            for old in [x for x in self._uploads if x not in needed]:
                self._uploads.pop(old).unlink(missing_ok=True)
            self._csv = None
            path = self._data / f"upload-{time.time_ns()}.csv"
            self._uploads[upload] = path
        elif (path := self._uploads.get(upload)) is None:
            raise NotPossible("Die Übertragung wurde unterbrochen, bitte neu wählen.")
        size = path.stat().st_size if path.exists() else 0
        if size + len(content) > UPLOAD_LIMIT:
            raise NotPossible("Die Datei ist größer als 500 MB.")
        self._space(len(content))
        with open(path, "ab") as file:
            file.write(content)
        return {"size": size + len(content)}

    def _client(self, data: dict[str, Any]) -> InfluxV1:
        """Access to the source, without an entry it is the own database."""
        if not str(data.get("url") or data.get("database") or "").strip():
            data = {"database": self._service.settings.connection.database}
        return self._service.source_client(data)

    async def explore(self, data: dict[str, Any]) -> dict[str, Any]:
        """Databases, measurements or fields of a source, to choose from."""
        client = self._service.source_client(data.get("connection") or {})
        result: dict[str, Any] = {}
        if not client.connection.database:
            return {
                "databases": [x for x in await client.databases() if x != "_internal"]
            }
        if name := data.get("measurement"):
            types = await client.fields(str(name))
            result["fields"] = [name for name in types if not name.startswith("logger_")]
            return result
        result["measurements"] = await client.measurements()
        return result

    async def statistics(self) -> list[dict[str, Any]]:
        """Entities with long-term statistics in Home Assistant."""
        found = await self._service.ha.command("recorder/list_statistic_ids")
        return sorted(
            (
                {
                    "id": x["statistic_id"],
                    "unit": x.get("display_unit_of_measurement")
                    or x.get("statistics_unit_of_measurement"),
                }
                for x in found
            ),
            key=lambda x: x["id"],
        )

    async def _source(
        self, data: dict[str, Any]
    ) -> tuple[DatabaseSource | MemorySource, dict[str, Any]]:
        """The chosen source and what the UI has to know about it."""
        entity_id, kind = str(data["entity"]), data.get("source")
        info: dict[str, Any] = {}
        source: DatabaseSource | MemorySource
        if kind == "influx":
            client = self._client(data.get("connection") or {})
            name = str(data.get("measurement") or "").strip()
            if not name:
                raise SourceError("Bitte die Messreihe der Quelle auswählen.")
            own = self._influx.connection
            if (client.connection.url, client.connection.database) == (
                own.url,
                own.database,
            ) and name == self._service.settings.measurement(entity_id):
                raise SourceError("Quelle und Ziel sind dieselbe Messreihe.")
            source = DatabaseSource(client, name, str(data.get("field") or ""))
        elif kind == "csv":
            file, source = await self._read_csv(data)
            info = {
                "columns": file.columns,
                "time": file.time,
                "value": file.value,
                "names": file.names,
                "skipped": file.skipped,
            }
        elif kind == "statistics":
            statistic = str(data.get("statistic") or entity_id)
            found = await self._service.ha.command(
                "recorder/statistics_during_period",
                start_time=utc_iso(0),
                statistic_ids=[statistic],
                period="hour",
                types=["mean", "min", "max", "state"],
            )
            entries = found.get(statistic, [])
            source = MemorySource(statistics_rows(entries, self._is_total(entity_id)))
            if not entries:
                raise SourceError(
                    f"Home Assistant hat keine Langzeitstatistik von {statistic}."
                )
        elif kind == "history":
            source = MemorySource(await self._recorded(entity_id))
            if not source.data:
                raise SourceError("Home Assistant hat keinen Verlauf dieser Entität.")
        else:
            raise SourceError("Unbekannte Quelle.")
        await source.open()
        return source, info

    async def _recorded(self, entity_id: str) -> list[Row]:
        """Attributes from the detailed history of HA, as fields."""
        name = self._service.settings.measurement(entity_id)
        first = await self._influx.neighbour(name, 0, before=False)
        if first is None:
            return []
        selected = self._service.settings.rules(entity_id).attributes or ()
        rows: list[Row] = []
        of = self._service.origin(entity_id)
        for ts, row in await self._service.recorded(of, first - DAY_NS, time.time_ns()):
            fields: Fields = {}
            if row["s"] not in NO_VALUE_STATES:
                add_attributes(fields, row.get("a") or {}, selected)
            rows.append((ts, fields))
        if state := self._service.states.get(of):
            # HA writes its history some seconds late, or not at all any more: what
            # was between the last entry and the present state is unknown
            now = to_ns(state["last_updated"])
            if not rows or now > rows[-1][0] + TOLERANCE_NS:
                if rows:
                    rows.append((rows[-1][0] + 2 * TOLERANCE_NS, {}))
                fields = {}
                if state["state"] not in NO_VALUE_STATES:
                    add_attributes(fields, state["attributes"], selected)
                rows.append((now, fields))
        return rows

    async def _read_csv(self, data: dict[str, Any]) -> tuple[CsvFile, MemorySource]:
        upload = str(data.get("upload") or "")
        path = self._uploads.get(upload)
        if path is None or not path.exists():
            raise SourceError("Bitte eine CSV-Datei auswählen.")
        zone_name = str(data.get("zone") or "UTC")
        only = str(data.get("only") or "")
        key = (upload, zone_name, data.get("time"), data.get("value"), only)
        if self._csv and self._csv[0] == key:
            return self._csv[1], self._csv[2]

        def read() -> tuple[CsvFile, MemorySource]:
            try:
                zone = ZoneInfo(zone_name)
            except (ZoneInfoNotFoundError, ValueError):
                zone = ZoneInfo("UTC")
            file = CsvFile(path, zone)
            for name in ("time", "value"):
                if (column := data.get(name)) is not None:
                    if int(column) not in range(len(file.columns)):
                        raise SourceError("Diese Spalte gibt es nicht.")
                    if int(column) != getattr(file, name):
                        setattr(file, name, int(column))
                        if name == "time":
                            file.clock = None
            return file, MemorySource(file.read(only))

        file, source = await asyncio.to_thread(read)
        self._csv = (key, file, source)
        return file, source

    async def _free(
        self, name: str, names: list[str], first: int, last: int, mode: str
    ) -> list[Range]:
        """Parts of the source range that may be written."""
        extent = await self._influx.extent(name, names) if names else None
        if mode == "replace" or extent is None:
            return [(first, last)]
        if mode == "before":
            return [(first, min(last, extent[0] - 1))] if first < extent[0] else []
        if mode != "gaps":
            raise InvalidSettings("Unbekannte Auswahl.")
        hours: set[int] = set()
        for field in names:
            slots = await self._influx.slots(name, field, first, last, 3600)
            hours |= {ts for ts, _ in slots}
        result: list[Range] = []
        begin = max(first, extent[0])
        if first < extent[0]:
            result.append((first, min(last, extent[0] - 1)))
        for hour in sorted(hours):
            if hour - begin >= GAP_HOURS * HOUR_NS:
                result.append((begin, hour - 1))
            begin = max(begin, hour + HOUR_NS)
        if last > extent[1]:
            result.append((max(first, extent[1] + 1), last))
        elif begin <= last:
            # The source ends before the next value of the target
            following = await self._influx.neighbour(name, last + 1, before=False)
            if following and following - begin >= GAP_HOURS * HOUR_NS:
                result.append((begin, last))
        return result

    async def _plan_import(self, data: dict[str, Any]) -> dict[str, Any]:
        entity_id = str(data["entity"])
        self._service.require_known(entity_id)
        source, info = await self._source(data)
        name = self._service.settings.measurement(entity_id)
        types = await self._influx.fields(name)
        names = [x for x in MAIN if x in types]
        extent = await source.extent()
        if extent is None:
            raise SourceError("In der Quelle gibt es keine Werte.")
        # Nothing from the future, it would hide the present values
        first, last = extent[0], min(extent[1], time.time_ns())
        mode = str(data.get("mode") or "before")
        if data["source"] == "history":
            raise InvalidSettings("Aus dem HA-Verlauf werden nur Attribute ergänzt.")
        ranges = await self._free(name, names, first, last, mode)
        return {
            "source": source,
            "info": info,
            "name": name,
            "types": types,
            "names": names,
            "first": first,
            "last": last,
            "mode": mode,
            "ranges": ranges,
            "factor": _decimal(data, "factor", 1.0),
            "offset": _decimal(data, "offset", 0.0),
        }

    async def _preview_import(self, data: dict[str, Any]) -> dict[str, Any]:
        if data.get("mode") == "fields":
            return await self._preview_fill(data)
        plan = await self._plan_import(data)
        entity_id = str(data["entity"])
        source, name, names = plan["source"], plan["name"], plan["names"]
        first, last = plan["first"], plan["last"]
        count = await source.count(plan["ranges"])
        extent = await self._influx.extent(name, names) if names else None
        replaced = 0
        if plan["mode"] == "replace" and names:
            replaced = await self._influx.count(name, names, first, last)
        checks: list[dict[str, Any]] = [
            {"text": "Zeitraum der Quelle", "detail": f"{_day(first)} bis {_day(last)}",
             "ok": True},
            {"text": "Ziel in InfluxDB", "ok": True,
             "detail": f"{_day(extent[0])} bis {_day(extent[1])}" if extent
             else "noch keine Werte"},
        ]  # fmt: skip
        hint = None
        if extent and self.is_number(entity_id):
            hint = await self._compare(plan, extent, checks)
        if plan["info"].get("skipped"):
            checks.append(
                {
                    "text": "Zeilen ohne Datum oder Wert",
                    "detail": f"{plan['info']['skipped']} werden ausgelassen",
                    "ok": None,
                }
            )
        begin, end = first, last
        if extent:
            begin = min(first, extent[0])
            end = max(last, extent[1])
            if plan["mode"] == "before" and first < extent[0]:
                end = min(end, extent[0] + (extent[0] - first) // 2)
        charts = []
        if extent:
            stored = await self._influx.summary(name, names, begin, end)
            charts.append({"name": "Ziel, schon vorhanden", "points": stored["chart"]})
        charts.append(
            {
                "name": "Quelle",
                "points": [
                    (ts, value * plan["factor"] + plan["offset"])
                    if plain_number(value) is not None
                    else (ts, value)
                    for ts, value in await source.chart(begin, end)
                ],
            }
        )
        return {
            "count": count,
            "replaced": replaced,
            "checks": checks,
            "factor_hint": hint,
            "from": begin // 1_000_000,
            "to": end // 1_000_000,
            "charts": self.charts(charts),
            **plan["info"],
        }

    @staticmethod
    def charts(charts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Milliseconds and numbers are enough for drawing."""
        return [
            chart
            | {
                "points": [
                    (ts // 1_000_000, value)
                    for ts, value in chart["points"]
                    if plain_number(value) is not None
                ]
            }
            for chart in charts
        ]

    async def _compare(
        self, plan: dict[str, Any], extent: Range, checks: list[dict[str, Any]]
    ) -> float | None:
        """Do both sources show the same where they overlap? Finds a wrong unit."""
        start = max(plan["first"], extent[0])
        end = min(plan["last"], extent[1])
        row: dict[str, Any] = {"text": "Vergleich in der Überschneidung"}
        checks.append(row)
        if end > start and plan["types"].get(FIELD_VALUE) in ("float", "integer"):
            end = min(end, start + OVERLAP_DAYS * DAY_NS)
            theirs = await plan["source"].hourly(start, end)
            ours = await self._influx.means(plan["name"], FIELD_VALUE, start, end, 3600)
            pairs = [
                (ours[ts], theirs[ts], theirs[ts] * plan["factor"] + plan["offset"])
                for ts in ours.keys() & theirs.keys()
            ]
            if len(pairs) >= 3:
                size = median(abs(a) for a, _, _ in pairs)
                off = median(abs(a - c) for a, _, c in pairs)
                share = off / size if size else (0.0 if off < 1e-9 else 1.0)
                row["ok"] = share <= 0.05
                row["detail"] = f"{len(pairs)} Stunden verglichen, Abweichung " + (
                    f"{share * 100:.1f} %" if share < 10 else "sehr groß"
                ).replace(".", ",")
                if row["ok"]:
                    return None
                row["detail"] += ", Einheit oder Faktor prüfen"
                ratios = [a / b for a, b, _ in pairs if abs(b) > 1e-9]
                ratio = median(ratios) if ratios else 0
                for factor in FACTORS:
                    for candidate in (float(factor), 1 / factor):
                        if ratio and abs(ratio / candidate - 1) < 0.05:
                            return candidate
                if ratio and abs(ratio - 1) < 0.05 and plan["factor"] != 1:
                    return 1.0
                return None
        row["ok"] = None
        row["detail"] = "nicht möglich, bitte die Einheit selbst prüfen"
        return None

    def _converter(
        self, entity_id: str, plan: dict[str, Any], attributes: bool
    ) -> Callable[[Fields], tuple[Fields, frozenset[str]] | None]:
        """Fields of the source in the format of the target."""
        types, factor, offset = plan["types"], plan["factor"], plan["offset"]
        settings = self._service.settings
        numbers = settings.entities.get(entity_id, {}).get("numbers", {})
        numeric = self.is_number(entity_id)
        as_bool = settings.rules(entity_id).store == STORE_BOOL

        def scaled(value: float) -> float:
            return float(f"{value * factor + offset:.12g}")

        def fits(name: str, value: Any) -> bool:
            match types.get(name):
                case "string":
                    return isinstance(value, str)
                case "boolean":
                    return isinstance(value, bool)
                case None:
                    return True
            return not isinstance(value, str)

        def convert(fields: Fields) -> tuple[Fields, frozenset[str]] | None:
            value, state = fields.get(FIELD_VALUE), fields.get(FIELD_STATE)
            if value is None:
                value = fields.get(FIELD_BOOL)
            if isinstance(value, str):
                try:
                    value = float(value)
                except ValueError:
                    state, value = state or value, None
            number: float | None = None
            if isinstance(value, bool):
                number = float(value)
            elif (known := plain_number(value)) is not None:
                number = scaled(known) if state is None else known
            if state is not None:
                state = single_line(str(state))
                if state in NO_VALUE_STATES:
                    return None
                mapped = numbers.get(state, pair_number(state))
                number = float(mapped) if mapped is not None else number
            result: Fields = {}
            if as_bool and number in (0, 1):
                result[FIELD_BOOL] = bool(number)
            else:
                if number is not None:
                    result[FIELD_VALUE] = number
                if state is not None and not numeric:
                    result[FIELD_STATE] = state
            if attributes:
                result |= {
                    key: float(x) if isinstance(x, int) and not isinstance(x, bool) else x
                    for key, x in fields.items()
                    if key not in MAIN and not key.startswith("logger_")
                }
            result = {key: x for key, x in result.items() if fits(key, x)}
            if result.keys().isdisjoint(MAIN):
                return None
            if FIELD_MIN in fields and FIELD_MAX in fields and FIELD_VALUE in result:
                low, high = sorted((scaled(fields[FIELD_MIN]), scaled(fields[FIELD_MAX])))
                result |= {FIELD_MIN: low, FIELD_MAX: high}
            integers = {
                key
                for key, x in result.items()
                if types.get(key) == "integer" and not isinstance(x, (str, bool))
            }
            if any(result[key] != int(result[key]) for key in integers):
                raise NotPossible(
                    "Das Ziel speichert nur ganze Zahlen, die Quelle auch Brüche."
                )
            return result, frozenset(integers)

        return convert

    async def _run_import(self, job: Job, data: dict[str, Any]) -> str:
        if data.get("mode") == "fields":
            return await self._run_fill(job, data)
        plan = await self._plan_import(data)
        entity_id, name = str(data["entity"]), plan["name"]
        ranges = plan["ranges"]
        job.total = await plan["source"].count(ranges)
        if not job.total:
            raise NotPossible("Hier gibt es nichts zu übernehmen.")
        convert = self._converter(entity_id, plan, bool(data.get("attributes")))
        tag = f"import-{time.time_ns() // 1_000_000}"
        # The values of a copy belong to the same series as the ones of the original
        of, source = self._service.origin(entity_id), name
        if of != entity_id:
            source = self._service.settings.entities[entity_id]["copy"]["source"]
        tags = build_tags(of, source, self._attributes(entity_id)) | {"source": tag}
        note = {
            "influx": str(data.get("measurement") or ""),
            "csv": "CSV-Datei",
            "statistics": "HA-Statistik",
        }[data["source"]]
        copy = self._service.journal.begin(name, "import", tag=tag, note=f"aus {note}")
        job.entry = copy.entry.id
        error: BaseException | None = None
        count = 0
        try:
            if plan["mode"] == "replace" and plan["names"]:
                start, end = ranges[0]
                self._space()
                async for points in self._influx.iter_points(name, start, end):
                    self.check()
                    await asyncio.to_thread(copy.add, points)
                copy.secure(start, end)
                await self.patiently(self._influx.delete_range, name, start, end)
            copy.span(ranges[0][0], ranges[-1][1])
            copy.register()
            async for rows in plan["source"].rows(ranges):
                self.check()
                points = []
                for ts, fields in rows:
                    if converted := convert(fields):
                        points.append(Point(name, tags, converted[0], ts, converted[1]))
                await self._write(points)
                count += len(points)
                job.done += len(rows)
            if not count:
                raise NotPossible("Keiner der Werte passt zu dieser Entität.")
            copy.entry.count = count
        except BaseException as err:
            error = err
            raise
        finally:
            await self.finish(copy, error)
        return f"{_amount(count)} übernommen."

    # --- missing attributes -------------------------------------------------

    async def _plan_fill(self, data: dict[str, Any]) -> _Filling:
        entity_id, kind = str(data["entity"]), data.get("source")
        self._service.require_known(entity_id)
        if kind not in ("influx", "history"):
            raise InvalidSettings("Diese Quelle kennt keine Attribute.")
        attributes = self._service.settings.rules(entity_id).attributes
        if not attributes:
            raise NotPossible(
                "Hier werden keine Attribute aufgezeichnet. Bitte zuerst auf der Seite"
                " der Entität die gewünschten einschalten."
            )
        name = self._service.settings.measurement(entity_id)
        types = await self._influx.fields(name)
        names = [x for x in MAIN if x in types]
        extent = await self._influx.extent(name, names) if names else None
        if extent is None:
            raise NotPossible("Im Ziel gibt es noch keine Werte zum Ergänzen.")
        source, _ = await self._source(data | {"field": ""})
        known = await source.extent()
        if known is None:
            raise SourceError("In der Quelle gibt es keine Werte.")
        # The state of HA is valid until now, another database may have ended
        last = time.time_ns() if kind == "history" else known[1] + TOLERANCE_NS
        # The times of both can differ by a microsecond, also at the first and last one
        start = max(known[0] - TOLERANCE_NS, extent[0])
        end = min(last, extent[1])
        # The row that was valid at the first point is older than it
        begin = await source.before(start)
        filler = Filler(
            source.rows([(begin, end + TOLERANCE_NS)]), field_names(attributes), types
        )
        note = "alle Attribute" if attributes == "all" else ", ".join(attributes)
        return _Filling(filler, name, names, start, end, note)

    async def _preview_fill(self, data: dict[str, Any]) -> dict[str, Any]:
        plan = await self._plan_fill(data)
        filler, start, end = plan.filler, plan.start, plan.end
        total = 0
        if start <= end:
            total = await self._influx.count(plan.name, plan.names, start, end)
        count, seen = 0, 0
        changed: list[Point] = []
        stored: list[Point] = []
        if total:
            async for points in self._influx.iter_points(plan.name, start, end):
                await filler.load(points[-1].ts)
                found = [x for x in map(filler.change, points) if x]
                count += len(found)
                seen += len(points)
                changed += found
                stored += points
                if seen >= FILL_SAMPLE:
                    break
        estimated = 0 < seen < total
        if estimated:
            count = round(count * total / seen)
        fields = [
            {
                "name": name,
                "attribute": name.removesuffix("_str").removesuffix("_"),
                "count": number,
                "example": filler.examples[name],
            }
            for name, number in sorted(filler.added.items(), key=lambda x: -x[1])
        ]
        charts = []
        numeric = [x["name"] for x in fields if plain_number(x["example"]) is not None]
        if numeric:
            for title, part in (("vorhanden", stored), ("ergänzt", changed)):
                values = [
                    (p.ts, {FIELD_VALUE: p.fields[numeric[0]]})
                    for p in part
                    if numeric[0] in p.fields
                ]
                if values:
                    shown = await MemorySource(values).chart(values[0][0], values[-1][0])
                    charts.append({"name": title, "points": shown})
        return {
            "count": count,
            "estimated": estimated,
            "fields": fields,
            "field": numeric[0] if numeric else None,
            "from": start // 1_000_000,
            "to": (stored[-1].ts if stored else end) // 1_000_000,
            "charts": self.charts(charts),
        }

    async def _run_fill(self, job: Job, data: dict[str, Any]) -> str:
        plan = await self._plan_fill(data)
        if plan.start > plan.end:
            raise NotPossible("Ziel und Quelle überschneiden sich nicht.")
        job.total = await self._influx.count(plan.name, plan.names, plan.start, plan.end)
        count = await self._rewrite(
            job,
            plan.name,
            "fill",
            plan.filler.change,
            plan.start,
            plan.end,
            prepare=plan.filler.load,
            note=plan.note,
        )
        if not count:
            return "Es hat nichts gefehlt."
        return f"{_amount(count)} ergänzt."

    # --- condense ---------------------------------------------------------

    def _condensable(self) -> list[str]:
        return [x for x in sorted(self._service.loggers) if self.is_number(x)]

    @staticmethod
    def _end(days: int, seconds: int, equal: bool) -> int:
        end = (time.time_ns() - days * DAY_NS) // HOUR_NS * HOUR_NS
        # Equal values know no slots
        return end if equal else end // (seconds * SECOND) * seconds * SECOND

    def _plan_condense(self, data: dict[str, Any]) -> _Condensing:
        days, seconds = _integer(data, "days"), _integer(data, "seconds")
        method = data.get("method") or "mean"
        if (
            method not in ("mean", "equal")
            or seconds not in (DISTANCES if method == "equal" else SLOTS)
            or not 1 <= days <= 3650
        ):
            raise InvalidSettings("Unbekannte Auswahl.")
        entity_id = str(data.get("entity") or "")
        if entity_id:
            self._service.require_known(entity_id)
            if method == "mean" and not self.is_number(entity_id):
                raise NotPossible(
                    "Einen Mittelwert gibt es nur bei Messwerten und Zählern."
                    " Bei Texten und Schaltern hilft „Gleiche Werte entfernen“."
                )
            entities = [entity_id]
        elif method == "equal":
            entities = sorted(self._service.loggers)
        else:
            entities = self._condensable()
        equal = method == "equal"
        end = self._end(days, seconds, equal)
        return _Condensing(entities, days, seconds, end, equal)

    def _reducer(self, entity_id: str, plan: _Condensing) -> Condenser | Thinner:
        if plan.equal:
            return Thinner(plan.seconds)
        return Condenser(plan.seconds, self._is_total(entity_id))

    async def _preview_condense(self, data: dict[str, Any]) -> dict[str, Any]:
        plan = self._plan_condense(data)
        if example := str(data.get("example") or ""):
            # Only another part of the chart, the numbers are known
            self._service.require_known(example)
            return await self._condensed_example(example, plan, data)
        before = after = 0
        affected = []
        estimated = False
        for entity_id in plan.entities:
            name = self._service.settings.measurement(entity_id)
            if plan.equal:
                old, new, exact = await self._equal_values(name, plan)
                estimated |= not exact
            else:
                old = await self._influx.count_field(
                    name, FIELD_VALUE, f"time < {plan.end}"
                )
                new, exact = await self._count_slots(name, old, plan)
                estimated |= not exact
            if not old:
                continue
            before += old
            after += new
            if old > new:
                affected.append({"id": entity_id, "before": old, "after": new})
        result = {
            "before": before,
            "after": after,
            "estimated": estimated,
            "entities": len(plan.entities),
            "affected": sorted(affected, key=lambda x: x["after"] - x["before"]),
            "charts": [],
        }
        if affected:
            found = result["affected"][0]["id"]
            # The chosen part stays while the slots are tried out
            view = data if data.get("of") == found else {}
            result |= await self._condensed_example(found, plan, view)
        return result

    async def _count_slots(
        self, name: str, old: int, plan: _Condensing
    ) -> tuple[int, bool]:
        """Number of means, from samples if the database had to count for minutes."""
        if not old:
            return 0, True
        count = self._influx.slot_count
        first = await self._influx.neighbour(name, 0, before=False) or 0
        slot = plan.seconds * SECOND
        if min(old, (plan.end - first) // slot) <= MOST_SLOTS:
            return await count(name, FIELD_VALUE, 0, plan.end - 1, plan.seconds), True
        step = (plan.end - first) // PROBES
        length = MOST_SLOTS // 4 // PROBES * slot
        seen = kept = 0
        for i in range(PROBES):
            begin = (first + i * step) // slot * slot
            until = min(begin + min(step, length), plan.end) - 1
            seen += await self._influx.count(name, [FIELD_VALUE], begin, until)
            kept += await count(name, FIELD_VALUE, begin, until, plan.seconds)
        return max(1, round(old * kept / seen)) if seen else old, False

    async def _equal_values(self, name: str, plan: _Condensing) -> tuple[int, int, bool]:
        """Number of points before and after, from samples if there are many."""
        types = await self._influx.fields(name)
        names = [x for x in MAIN if x in types]
        old = await self._influx.count(name, names, 0, plan.end - 1) if names else 0
        if not old:
            return 0, 0, True
        first = await self._influx.neighbour(name, 0, before=False) or 0
        last = await self._influx.neighbour(name, plan.end, before=True) or first
        single = len(plan.entities) == 1
        size = SAMPLE if single else SAMPLE // 5
        read = kept = 0
        exact = old <= size
        for share in (0,) if exact else SAMPLES_AT if single else SAMPLES_AT[1:]:
            thinner = Thinner(plan.seconds)
            begin = first + int((last - first) * share)
            async for points in self._influx.iter_points(name, begin, last):
                thinner.add(points)
                if thinner.before >= size and not exact:
                    break
            read += thinner.before
            kept += len(thinner.take())
        if exact:
            return read, kept, True
        return old, min(old, max(1, round(old * kept / read))) if read else old, False

    async def _condensed_example(
        self, entity_id: str, plan: _Condensing, data: dict[str, Any]
    ) -> dict[str, Any]:
        name = self._service.settings.measurement(entity_id)
        field = FIELD_VALUE
        if plan.equal and FIELD_VALUE not in await self._influx.fields(name):
            field = FIELD_BOOL

        def reduce(points: list[Point]) -> list[Point]:
            reducer = self._reducer(entity_id, plan)
            reducer.add(points)
            return reducer.take()

        def draw(point: Point) -> Any:
            return point.fields.get(FIELD_VALUE, point.fields.get(FIELD_BOOL))

        return await self._example(
            entity_id, plan.seconds, plan.end, [field], reduce, draw, data
        )

    async def _example(
        self,
        entity_id: str,
        seconds: int,
        before: int,
        names: list[str],
        reduce: Callable[[list[Point]], list[Point]],
        draw: Callable[[Point], Any],
        data: dict[str, Any],
    ) -> dict[str, Any]:
        """A part of what would be changed, before and after.

        Without a wish it is the part of the last days in which most happens.
        """
        name = self._service.settings.measurement(entity_id)
        slot = seconds * SECOND
        first = await self._influx.neighbour(name, 0, before=False) or before
        last = await self._influx.neighbour(name, before, before=True) or before
        if data.get("from") is not None and data.get("to") is not None:
            start, end = (_integer(data, key) * 1_000_000 for key in ("from", "to"))
            length = min(max(end - start, MIN_VIEW), last - first + 2 * MIN_VIEW)
            # Beside the values there is nothing to see
            start = max(min(start, last - length // 2), first - length // 2)
        else:
            length = (
                next((x for x in VIEWS if x >= VIEW_SLOTS * seconds), VIEWS[-1]) * SECOND
            )
            start = last - length
            since = max(first, last - max(7 * DAY_NS, 8 * length))
            busy = await self._influx.liveliest(
                name, names[0], since, before - 1, length // SECOND
            )
            if busy is not None:
                # The newest slot has just begun, the chart should still be full
                start = min(busy, start)
        start = start // slot * slot
        end = min(start + length, before)
        number = await self._influx.count(name, names, start, end - 1)
        if number > VIEW_POINTS:
            end = max(start + slot, start + (end - start) * VIEW_POINTS // number)
        points = await self._influx.points(name, start, end - 1, 2 * VIEW_POINTS)
        reduced = reduce(points)
        charts = []
        for title, found in (("vorher", points), ("danach", reduced)):
            rows = [(p.ts, {FIELD_VALUE: draw(p)}) for p in found]
            shown = await MemorySource(rows).chart(start, end) if rows else []
            charts.append({"name": title, "points": shown})
        result = self.charts(charts)
        if any(FIELD_MIN in p.fields for p in reduced):
            result[1]["band"] = _band(reduced, start, end)
        return {
            "example": entity_id,
            "from": start // 1_000_000,
            "to": end // 1_000_000,
            "first": first // 1_000_000,
            "last": last // 1_000_000,
            "shown": [len(points), len(reduced)],
            "charts": result,
        }

    async def _run_condense(self, job: Job, data: dict[str, Any]) -> str:
        plan = self._plan_condense(data)
        group = f"condense-{time.time_ns()}"
        before = after = 0
        done: list[Entry] = []
        amounts = [await self._old_values(x, 0, plan) for x in plan.entities]
        job.total = sum(amounts)
        over = 0
        try:
            for i, entity_id in enumerate(plan.entities):
                show = self._steps_of(job, entity_id, i, len(plan.entities))
                old, new, entry = await self._condense(
                    entity_id, 0, plan, group, job, show
                )
                before, after = before + old, after + new
                done += [entry] if entry else []
                over += amounts[i]
                job.done = over
        except (Exception, Cancelled):
            await self._take_back(done)
            raise
        job.entry = done[0].id if done else ""
        # A copy gets no new values
        rule = data.get("rule") and not self._service.is_copy(str(data.get("entity")))
        if rule:
            for entity_id in plan.entities:
                record = self._service.settings.entity(entity_id)
                record["condense"] = {
                    "days": plan.days,
                    "seconds": plan.seconds,
                    "done": plan.end,
                    "method": "equal" if plan.equal else "mean",
                }
            self._service.settings.save()
        if not done:
            return "Es gab noch nichts zu verdichten." + (
                " Die Regel gilt ab jetzt." if rule else ""
            )
        return _shrunk(before, after)

    def _steps_of(
        self, job: Job, entity_id: str, number: int, count: int
    ) -> Callable[[int], None]:
        """Shows where a job is: which one of several, and the month."""
        name = f"{self._service.name(entity_id)}, {number + 1} von {count}"

        def show(ts: int) -> None:
            month = time.strftime("%m.%Y", time.localtime(ts / SECOND))
            job.step = f"{name}, {month}" if count > 1 else month

        if count > 1:
            job.step = name
        return show

    async def _old_values(self, entity_id: str, start: int, plan: _Condensing) -> int:
        """Values that a job has to go through."""
        name = self._service.settings.measurement(entity_id)
        names = [FIELD_VALUE]
        if plan.equal:
            types = await self.patiently(self._influx.fields, name)
            names = [x for x in MAIN if x in types] or names
        count = self._influx.count
        return await self.patiently(count, name, names, start, plan.end - 1)

    async def _take_back(self, done: list[Entry]) -> None:
        """All or nothing, also with several entities."""
        if done and self.working:
            self.job.step = "Alles kommt zurück"
        for entry in reversed(done):
            self._service.journal.mark_interrupted(entry)
            await self.restore(entry)

    async def _condense(
        self,
        entity_id: str,
        start: int,
        plan: _Condensing,
        group: str,
        job: Job,
        show: Callable[[int], None],
    ) -> tuple[int, int, Entry | None]:
        """Condense one measurement week by week."""
        influx, end, seconds = self._influx, plan.end, plan.seconds
        name = self._service.settings.measurement(entity_id)
        slot = seconds * SECOND
        first = await self.patiently(influx.neighbour, name, start, False)
        if first is None or first >= end:
            return 0, 0, None
        names = [FIELD_VALUE]
        if plan.equal:
            types = await self.patiently(influx.fields, name)
            names = [x for x in MAIN if x in types] or [FIELD_VALUE]
        reducer = self._reducer(entity_id, plan)
        copy = self._service.journal.begin(name, "condense", group=group, note=plan.note)
        begin = max(start, first if plan.equal else first // slot * slot)
        before = after = 0
        error: BaseException | None = None
        try:
            while begin < end:
                self.check()
                show(begin)
                until = min((begin // WEEK_NS + 1) * WEEK_NS, end)
                old = await self.patiently(influx.count, name, names, begin, until - 1)
                if not old:
                    # Jump over long times without any value
                    following = await self.patiently(influx.neighbour, name, until, False)
                    if following is None:
                        break
                    begin = max(until, following // WEEK_NS * WEEK_NS)
                    continue
                if (
                    isinstance(reducer, Condenser)
                    and await self.patiently(
                        influx.slot_count, name, FIELD_VALUE, begin, until - 1, seconds
                    )
                    == old
                ):
                    reducer.remember(
                        await self.patiently(
                            influx.points, name, until - CARRY_NS, until - 1
                        )
                    )
                    job.done += old
                else:
                    old, new = await self._condense_week(copy, reducer, begin, until, job)
                    before, after = before + old, after + new
                begin = until
        except BaseException as err:
            error = err
            raise
        finally:
            if copy.entry.ranges:
                copy.entry.count = before
                await self.finish(copy, error)
            else:
                copy.abort()
        return before, after, copy.entry if copy.entry.ranges else None

    async def _condense_week(
        self,
        copy: JournalWriter,
        reducer: Condenser | Thinner,
        start: int,
        end: int,
        job: Job,
    ) -> tuple[int, int]:
        influx, name = self._influx, copy.entry.measurement
        self._space()
        await asyncio.to_thread(copy.mark)
        async for points in influx.iter_points(name, start, end - 1):
            self.check()
            await asyncio.to_thread(copy.add, points)
            reducer.add(points)
            job.done += len(points)
        before = reducer.before
        result = reducer.take()
        if len(result) < before:
            await asyncio.to_thread(copy.secure, start, end - 1)
            await self.patiently(influx.delete_range, name, start, end - 1)
            await self._write(result)
        else:
            await asyncio.to_thread(copy.rollback)
        return before, len(result)

    def condense_rules(self) -> list[dict[str, Any]]:
        """Entities that are condensed automatically."""
        return [
            {"id": entity_id, **record["condense"]}
            for entity_id, record in sorted(self._service.settings.entities.items())
            if record.get("condense")
        ]

    def remove_rule(self, entity_id: str | None) -> None:
        """Stop condensing automatically, for one entity or for all."""
        for key, record in self._service.settings.entities.items():
            if entity_id in (None, key):
                record.pop("condense", None)
        self._service.settings.save()

    async def _run_rules(self, job: Job, _: dict[str, Any]) -> str:
        group = f"condense-{time.time_ns()}"
        rules = [x for x in self.condense_rules() if x["id"] in self._service.loggers]
        plans = []
        for rule in rules:
            days, start = rule["days"], rule["done"]
            equal = rule.get("method") == "equal"
            end = self._end(days, rule["seconds"], equal)
            if end - start >= (WEEK_NS if days >= 30 else DAY_NS):
                plan = _Condensing([rule["id"]], days, rule["seconds"], end, equal)
                plans.append((rule["id"], start, plan))
        amounts = [await self._old_values(*each) for each in plans]
        job.total = sum(amounts)
        before = after = over = 0
        for i, (entity_id, start, plan) in enumerate(plans):
            show = self._steps_of(job, entity_id, i, len(plans))
            old, new, entry = await self._condense(
                entity_id, start, plan, group, job, show
            )
            before, after = before + old, after + new
            job.entry = entry.id if entry else job.entry
            record = self._service.settings.entity(entity_id)
            if "condense" in record:
                record["condense"]["done"] = plan.end
            self._service.settings.save()
            over += amounts[i]
            job.done = over
        if not before:
            return "Es gab noch nichts zu verdichten."
        return _shrunk(before, after)

    async def loop(self) -> None:
        """Condense by rule, once per night."""
        while True:
            await asyncio.sleep(300)
            self.copies.purge()
            now = time.localtime()
            today = time.strftime("%Y-%m-%d", now)
            if (
                now.tm_hour in RULE_HOURS
                and today != self._rules_day
                and not self.running
                and self._service.writer.connected
                and self.condense_rules()
            ):
                self._rules_day = today
                await self.start({"kind": "rules"})

    # --- outliers ---------------------------------------------------------

    async def _preview_outliers(self, data: dict[str, Any]) -> dict[str, Any]:
        entity_id = str(data["entity"])
        self._service.require_known(entity_id)
        if not self.is_number(entity_id):
            raise NotPossible("Ausreißer gibt es nur bei Messwerten und Zählern.")
        name = self._service.settings.measurement(entity_id)
        start, end = _integer(data, "from") * 1_000_000, time.time_ns()
        low, high = _decimal(data, "low", None), _decimal(data, "high", None)
        jump = _decimal(data, "jump", None)
        if jump is not None and jump <= 0:
            raise InvalidSettings("Der Sprung muss größer als 0 sein.")
        extent = await self._influx.extent(name, [FIELD_VALUE])
        if extent is None:
            raise NotPossible("Diese Messreihe hat noch keine Zahlen.")
        start = max(start, extent[0])
        summary = await self._influx.summary(name, [FIELD_VALUE], start, end)
        result = {
            "from": start // 1_000_000,
            "to": end // 1_000_000,
            "min": summary["min"],
            "max": summary["max"],
            "total": summary["count"],
            "charts": self.charts([{"name": "Wert", "points": summary["chart"]}]),
            "points": [],
            "more": False,
        }
        found: list[Point] = []
        if low is not None or high is not None:
            key = ident(FIELD_VALUE)
            limits = [f"{key} < {low!r}"] if low is not None else []
            limits += [f"{key} > {high!r}"] if high is not None else []
            found = await self._influx.points(
                name,
                start,
                end,
                OUTLIER_LIMIT + 1,
                condition=f" AND ({' OR '.join(limits)})",
            )
        if jump is not None and len(found) <= OUTLIER_LIMIT:
            known = {(p.ts, tuple(sorted(p.tags.items()))) for p in found}
            async for point in self._spikes(name, start, end, jump):
                if (point.ts, tuple(sorted(point.tags.items()))) not in known:
                    found.append(point)
                if len(found) > OUTLIER_LIMIT:
                    break
        found.sort(key=lambda point: point.ts)
        result["more"] = len(found) > OUTLIER_LIMIT
        for point in found[:OUTLIER_LIMIT]:
            before = None
            if len(found) <= 100:
                before = await self._influx.number_before(name, point.ts)
            result["points"].append(
                {
                    "time": str(point.ts),
                    "tags": point.tags,
                    "value": point.fields.get(FIELD_VALUE),
                    "before": before,
                }
            )
        return result

    async def _spikes(
        self, name: str, start: int, end: int, jump: float
    ) -> AsyncIterator[Point]:
        """Values that jump away and come back shortly after."""
        base: float | None = None
        away: list[Point] = []
        async for points in self._influx.iter_points(name, start, end):
            for point in points:
                number = plain_number(point.fields.get(FIELD_VALUE))
                if number is None:
                    continue
                if base is None or abs(number - base) <= jump:
                    for found in away:
                        yield found
                    away.clear()
                    base = number
                    continue
                away.append(point)
                if point.ts - away[0].ts > SPIKE_NS:
                    # It stays, so it is the new normal
                    away.clear()
                    base = number

    async def _run_outliers(self, job: Job, data: dict[str, Any]) -> str:
        entity_id = str(data["entity"])
        targets = [(int(p["time"]), dict(p["tags"])) for p in data["points"]]
        if not targets:
            raise NotPossible("Es sind keine Werte ausgewählt.")
        job.total = len(targets)
        entry = await self._service.remove_points(entity_id, targets, "")
        job.entry, job.done = entry.id, entry.count
        return f"{_amount(entry.count)} entfernt."

    # --- change -----------------------------------------------------------

    def _plan_change(self, data: dict[str, Any]) -> tuple[str, int, int, str, str]:
        entity_id = str(data["entity"])
        self._service.require_known(entity_id)
        start = _integer(data, "from") * 1_000_000
        end = _integer(data, "to") * 1_000_000 + 999_999
        action = data.get("action")
        if action not in ("delete", "set", "scale") or end < start:
            raise InvalidSettings("Unbekannte Auswahl.")
        name = self._service.settings.measurement(entity_id)
        return name, start, end, action, str(data.get("field") or "")

    def _changer(
        self, data: dict[str, Any], action: str, field: str
    ) -> Callable[[Point], Point | None]:
        """New version of a point, None if it is not concerned."""
        factor = _decimal(data, "factor", 1.0)
        offset = _decimal(data, "offset", 0.0)
        text = str(data.get("value") or "")
        key = field or FIELD_VALUE

        def change(point: Point) -> Point | None:
            if action == "set":
                fields = self._service.corrected(str(data["entity"]), point, field, text)
                if fields is None:
                    return None
            else:
                number = plain_number(point.fields.get(key))
                if number is None or (not field and FIELD_STATE in point.fields):
                    return None
                fields = {key: float(f"{number * factor + offset:.12g}")}
                if not field:
                    for extreme in (FIELD_MIN, FIELD_MAX):
                        if (known := plain_number(point.fields.get(extreme))) is not None:
                            fields[extreme] = float(f"{known * factor + offset:.12g}")
                    if factor < 0 and FIELD_MIN in fields and FIELD_MAX in fields:
                        fields[FIELD_MIN], fields[FIELD_MAX] = (
                            fields[FIELD_MAX],
                            fields[FIELD_MIN],
                        )
            for name in point.int_fields & fields.keys():
                fields[name] = round(fields[name])
            return replace(point, fields=fields | {FIELD_CORRECTED: True})

        return change

    async def _preview_change(self, data: dict[str, Any]) -> dict[str, Any]:
        name, start, end, action, field = self._plan_change(data)
        types = await self._influx.fields(name)
        names = self._service.field_names(field, types)
        known = [x for x in names if x in types]
        count = await self._influx.count(name, known, start, end) if known else 0
        span = max(end - start, 60 * SECOND)
        begin, until = start - span, min(end + span, time.time_ns())
        until = max(until, end)
        stored = await self._influx.summary(name, known, begin, until)
        charts = [{"name": "jetzt", "points": stored["chart"]}]
        if action != "delete" and count:
            change = self._changer(data, action, field)
            sample = await self._influx.points(name, start, end, 2000)
            changed = [x for x in map(change, sample) if x]
            charts.append(
                {
                    "name": "danach",
                    "points": [
                        (p.ts, p.fields.get(field or FIELD_VALUE)) for p in changed
                    ],
                }
            )
        return {
            "count": count,
            "from": begin // 1_000_000,
            "to": until // 1_000_000,
            "charts": self.charts(charts),
        }

    async def _run_change(self, job: Job, data: dict[str, Any]) -> str:
        name, start, end, action, field = self._plan_change(data)
        if action == "delete":
            entry = await self._service.remove_range(
                str(data["entity"]), start, end, field
            )
            job.entry = entry.id
            return f"{_amount(entry.count)} gelöscht."
        change = self._changer(data, action, field)
        count = await self._rewrite(job, name, "change", change, start, end)
        if not count:
            raise NotPossible("In diesem Zeitraum gibt es keine passenden Werte.")
        return f"{_amount(count)} geändert."

    async def _rewrite(
        self,
        job: Job | None,
        name: str,
        action: str,
        change: Callable[[Point], Point | None],
        start: int,
        end: int,
        prepare: Callable[[int], Awaitable[None]] | None = None,
        note: str = "",
    ) -> int:
        """Write points again with other fields, in portions and with a copy.

        prepare: called before each portion with the time of its last point.
        """
        copy = self._service.journal.begin(name, action, note=note)
        if job:
            job.entry = copy.entry.id
        error: BaseException | None = None
        count = 0
        joined = False
        try:
            async for points in self._influx.iter_points(name, start, end):
                self.check()
                if prepare:
                    await prepare(points[-1].ts)
                    if job:
                        job.done += len(points)
                changed = [x for x in map(change, points) if x]
                if not changed:
                    joined = False
                    continue
                self._space()
                await asyncio.to_thread(copy.add, points)
                await asyncio.to_thread(
                    copy.secure, points[0].ts, points[-1].ts, joined=joined
                )
                joined = True
                await self._write(changed)
                count += len(changed)
                if job and not prepare:
                    job.done += len(changed)
            copy.entry.count = count
        except BaseException as err:
            error = err
            raise
        finally:
            if copy.entry.ranges:
                await self.finish(copy, error)
            else:
                copy.abort()
        if not count and job:
            job.entry = ""
        return count

    # --- numbers of texts ---------------------------------------------------

    def _dated(self, entity_id: str) -> bool:
        return self._service.settings.rules(entity_id).store == STORE_TIME

    async def undated(self, name: str) -> int:
        """Stored dates without their Unix time."""
        types = await self._influx.fields(name)
        if types.get(FIELD_STATE) != "string":
            return 0
        both = f"{ident(FIELD_STATE)} =~ /^[0-9]{{4}}-[0-9][0-9]-[0-9][0-9]/"
        dates = await self._influx.count_field(name, FIELD_STATE, both)
        done = await self._influx.count_field(name, FIELD_VALUE, both)
        return max(0, dates - done)

    async def _preview_map(self, data: dict[str, Any]) -> dict[str, Any]:
        """All texts of a measurement with their numbers."""
        entity_id = str(data["entity"])
        self._service.require_known(entity_id)
        name = self._service.settings.measurement(entity_id)
        if self._dated(entity_id):
            return {"dates": True, "count": await self.undated(name), "texts": []}
        types = await self._influx.fields(name)
        if types.get(FIELD_STATE) != "string":
            raise NotPossible("In dieser Messreihe stehen keine Texte.")
        texts = await self._influx.texts(name, FIELD_STATE, TEXTS + 1)
        chosen = clean_numbers(data.get("numbers") or {})
        # On a copy, a preview must not assign any numbers
        record = deepcopy(self._service.settings.entities.get(entity_id, {}))
        numbers = StateNumbers(record)
        domain = self._service.origin(entity_id).partition(".")[0]
        attributes = self._attributes(entity_id)
        rows = []
        for text in texts[:TEXTS]:
            number = (
                chosen[text] if text in chosen else numbers.get(text, domain, attributes)
            )
            condition = f"{ident(FIELD_STATE)} = {quoted(text)}"
            rows.append(
                {
                    "text": text,
                    "number": number,
                    "count": await self._influx.count_field(name, FIELD_STATE, condition),
                    "wrong": 0
                    if number is None
                    else await self._service.differing(name, {text: number}),
                }
            )
        return {
            "dates": False,
            "texts": sorted(rows, key=lambda x: -x["count"]),
            "more": len(texts) > TEXTS,
            "count": sum(row["wrong"] for row in rows),
        }

    async def _run_map(self, job: Job, data: dict[str, Any]) -> str:
        entity_id = str(data["entity"])
        self._service.require_known(entity_id)
        if not self._dated(entity_id) and (
            chosen := clean_numbers(data.get("numbers") or {})
        ):
            # New values get the same numbers as the stored ones
            self._service.set_numbers(entity_id, chosen)
        name = self._service.settings.measurement(entity_id)
        types = await self._influx.fields(name)
        if types.get(FIELD_STATE) == "string":
            job.total = (await self._preview_map(data))["count"]
        count = await self.remap(entity_id, job)
        return f"{_amount(count)} mit neuer Zahl." if count else "Alle Zahlen passen."

    async def remap(self, entity_id: str, job: Job | None = None) -> int:
        """Give all stored texts the number they would get today."""
        name = self._service.settings.measurement(entity_id)
        dated = self._dated(entity_id)
        numbers = self._service.mapped(entity_id)
        if not dated and not await self._service.differing(name, numbers):
            return 0

        def change(point: Point) -> Point | None:
            text = point.fields.get(FIELD_STATE)
            if not isinstance(text, str):
                return None
            number = unix_time(text) if dated else numbers.get(text)
            if number is None or point.fields.get(FIELD_VALUE) == number:
                return None
            if FIELD_VALUE in point.int_fields and number != int(number):
                raise NotPossible("Hier gehen in InfluxDB nur ganze Zahlen.")
            return replace(point, fields={FIELD_VALUE: float(number)})

        return await self._rewrite(job, name, "map", change, 0, time.time_ns())

    # --- steps ------------------------------------------------------------------

    async def _no_state(self, entity_id: str, types: dict[str, str]) -> str:
        """Why an entity has no fixed states, empty if it has some."""
        attributes = self._attributes(entity_id)
        measured = (
            "Das geht nur mit festen Zuständen wie Schaltern, Ventilen oder"
            " Betriebsarten. Messwerte und Zähler bleiben, wie sie sind."
        )
        if (
            attributes.get("unit_of_measurement")
            or attributes.get("state_class")
            or self._is_total(entity_id)
        ):
            return measured
        named = types.get(FIELD_STATE) == "string" or FIELD_BOOL in types
        if named and not self.is_number(entity_id):
            return ""
        if FIELD_VALUE not in types:
            return "" if named else "Diese Messreihe hat noch keine Werte."
        # Also if the entity is away: the stored numbers tell what it is
        name = self._service.settings.measurement(entity_id)
        found = await self._influx.texts(name, FIELD_VALUE, MOST_STATES + 1)
        if len(found) > MOST_STATES or any(
            plain_number(x) is None or x != int(x) for x in found
        ):
            return measured
        return ""

    async def _plan_steps(self, data: dict[str, Any]) -> _Stepping:
        seconds = _integer(data, "seconds")
        if seconds not in REPEATS:
            raise InvalidSettings("Unbekannte Auswahl.")
        types = await self._influx.all_fields()
        settings = self._service.settings
        if entity_id := str(data.get("entity") or ""):
            self._service.require_known(entity_id)
            own = types.get(settings.measurement(entity_id), {})
            if reason := await self._no_state(entity_id, own):
                raise NotPossible(reason)
            entities = [entity_id]
        else:
            entities = [
                x
                for x in sorted(self._service.loggers)
                if not await self._no_state(x, types.get(settings.measurement(x), {}))
            ]
        return _Stepping(entities, seconds, time.time_ns())

    async def _find_outages(
        self, names: list[str], fresh: bool = False
    ) -> list[Gap] | None:
        """Times in which Home Assistant recorded nothing, remembered for a while."""
        extents = [await self._influx.extent(name, list(MAIN)) for name in names]
        found = [x for x in extents if x]
        if not found:
            return None
        start, end = min(x[0] for x in found), max(x[1] for x in found)
        connection = self._influx.connection
        key = [connection.url, connection.database]
        if (known := self._outages) and not fresh:
            database, since, until, at, outages = known
            if (
                database == key
                and since <= start
                and end <= until
                and time.monotonic() - at < OUTAGES_SECONDS
            ):
                return outages
        everyone = sorted({x.measurement for x in self._service.loggers.values()})
        outages = await find_outages(self._influx, everyone, start, end)
        self._outages = (key, start, end, time.monotonic(), outages)
        return outages

    async def _count_steps(
        self, name: str, plan: _Stepping, outages: list[Gap], most: int
    ) -> tuple[Stepper, float]:
        """Count what is missing. The factor is above 1 if only samples were read."""
        influx = self._influx
        counts = await influx.counts(name, 0, plan.end)
        total = max((counts.get(x, 0) for x in MAIN), default=0)
        stepper = Stepper(plan.seconds, outages)
        if total <= most:
            async for points in influx.iter_points(name, 0, plan.end):
                for _ in stepper.add(points):
                    pass
            return stepper, 1.0
        first = await influx.neighbour(name, 0, before=False) or 0
        last = await influx.neighbour(name, plan.end, before=True) or first
        read = 0
        for share in SAMPLES_AT:
            part = Stepper(plan.seconds, outages)
            begin = first + int((last - first) * share)
            async for points in influx.iter_points(name, begin, last):
                for _ in part.add(points):
                    pass
                if part.before >= most // len(SAMPLES_AT):
                    break
            read += part.before
            part.steps += stepper.steps
            part.repeated += stepper.repeated
            part.unknown += stepper.unknown
            part.recent = part.recent or stepper.recent
            stepper = part
        return stepper, max(1.0, total / read) if read else 1.0

    async def _preview_steps(self, data: dict[str, Any]) -> dict[str, Any]:
        if example := str(data.get("example") or ""):
            # Only another part of the chart, the numbers are known
            self._service.require_known(example)
            return await self._stepped_example(example, _integer(data, "seconds"), data)
        plan = await self._plan_steps(data)
        settings = self._service.settings
        names = [settings.measurement(x) for x in plan.entities]
        outages = await self._find_outages(names)
        single = len(plan.entities) == 1
        steps = repeated = unknown = 0
        estimated = False
        affected = []
        recent: dict[str, list[int]] = {}
        for entity_id, name in zip(plan.entities, names, strict=True):
            found, factor = await self._count_steps(
                name, plan, outages or [], STEP_SAMPLE if single else STEP_SAMPLE_EACH
            )
            estimated |= factor > 1
            steps += round(found.steps * factor)
            repeated += round(found.repeated * factor)
            unknown += round(found.unknown * factor)
            if count := round((found.steps + found.repeated) * factor):
                affected.append({"id": entity_id, "count": count})
            recent[entity_id] = found.recent
        result = {
            "steps": steps,
            "repeated": repeated,
            "count": steps + repeated,
            "unknown": unknown,
            "outages": None if outages is None else len(outages),
            "estimated": estimated,
            "entities": len(plan.entities),
            "affected": sorted(affected, key=lambda x: -x["count"]),
            "numberless": await self._numberless(plan.entities[0]) if single else 0,
            "charts": [],
        }
        if affected:
            shown = result["affected"][0]["id"]
            view = data if data.get("of") == shown else {}
            if view.get("from") is None:
                # The last changes, with some room beside them
                name = settings.measurement(shown)
                last = await self._influx.neighbour(name, plan.end, before=True)
                times = recent[shown] or [last or plan.end]
                length = max(1.2 * (times[-1] - times[0]) / SECOND, VIEWS[1])
                length = next((x for x in VIEWS if x >= length), VIEWS[-1]) * 1000
                end = min(times[-1] // 1_000_000 + length // 10, plan.end // 1_000_000)
                view = {"from": end - length, "to": end}
            result |= await self._stepped_example(shown, plan.seconds, view)
        return result

    async def _numberless(self, entity_id: str) -> int:
        """Stored texts without a number, no chart can draw a line with them."""
        rules = self._service.settings.rules(entity_id)
        if rules.store == STORE_BOOL or not self._service.mapped(entity_id):
            return 0
        counts = await self._influx.counts(self._service.settings.measurement(entity_id))
        return max(0, counts.get(FIELD_STATE, 0) - counts.get(FIELD_VALUE, 0))

    async def _stepped_example(
        self, entity_id: str, seconds: int, data: dict[str, Any]
    ) -> dict[str, Any]:
        name = self._service.settings.measurement(entity_id)
        outages = await self._find_outages([name]) or []
        types = await self._influx.fields(name)
        numbers: dict[str, float] = {}

        def learn(points: list[Point]) -> None:
            """Every text needs a number to be drawn, unknown ones get the next free."""
            texts = {}
            for point in points:
                if isinstance(text := point.fields.get(FIELD_STATE), str):
                    known = plain_number(point.fields.get(FIELD_VALUE))
                    texts[text] = texts.get(text) if known is None else known
            mapped = self._service.mapped(entity_id)
            for text, known in texts.items():
                number = known if known is not None else mapped.get(text)
                number = pair_number(text) if number is None else number
                if number is not None:
                    numbers[text] = float(number)
            for text in sorted(texts.keys() - numbers.keys()):
                numbers[text] = max(numbers.values(), default=-1.0) + 1

        def add(points: list[Point]) -> list[Point]:
            learn(points)
            found = [*Stepper(seconds, outages).add(points), *points]
            return sorted(found, key=lambda point: point.ts)

        def draw(point: Point) -> float | None:
            if isinstance(text := point.fields.get(FIELD_STATE), str):
                return numbers.get(text)
            value = point.fields.get(FIELD_VALUE, point.fields.get(FIELD_BOOL))
            return None if value is None else float(value)

        result = await self._example(
            entity_id,
            1,
            time.time_ns(),
            [x for x in MAIN if x in types] or [FIELD_VALUE],
            add,
            draw,
            data,
        )
        return result | {"texts": [[x, text] for text, x in numbers.items()]}

    async def _run_steps(self, job: Job, data: dict[str, Any]) -> str:
        plan = await self._plan_steps(data)
        names = [self._service.settings.measurement(x) for x in plan.entities]
        job.step = "Ausfälle suchen"
        outages = await self._find_outages(names, fresh=True) or []
        group = f"steps-{time.time_ns()}"
        amounts = []
        for name in names:
            counts = await self.patiently(self._influx.counts, name, 0, plan.end)
            amounts.append(max((counts.get(x, 0) for x in MAIN), default=0))
        job.total, over = sum(amounts), 0
        done: list[Entry] = []
        try:
            for i, name in enumerate(names):
                show = self._steps_of(job, plan.entities[i], i, len(names))
                entry = await self._add_steps(name, plan, outages, group, job, show)
                done += [entry] if entry else []
                over += amounts[i]
                job.done = over
        except (Exception, Cancelled):
            await self._take_back(done)
            raise
        if not done:
            return "Es fehlen keine Stufen."
        job.entry = done[0].id
        return f"{_amount(sum(entry.count for entry in done))} ergänzt."

    async def _add_steps(
        self,
        name: str,
        plan: _Stepping,
        outages: list[Gap],
        group: str,
        job: Job,
        show: Callable[[int], None],
    ) -> Entry | None:
        """Add what is missing in one measurement, existing points stay untouched."""
        stepper = Stepper(plan.seconds, outages)
        copy = self._service.journal.begin(name, "steps", group=group, note=plan.note)
        entry = copy.entry
        error: BaseException | None = None
        joined = False
        try:
            async for points in self._influx.iter_points(name, 0, plan.end):
                self.check()
                show(points[0].ts)
                job.done += len(points)
                new = stepper.add(points)
                if (first := next(new, None)) is None:
                    joined = False
                    continue
                self._space()
                await asyncio.to_thread(copy.add, points)
                # The first step is right before the first point of this portion
                start = min(first.ts, points[0].ts)
                entry.start = min(entry.start, start)
                await asyncio.to_thread(copy.secure, start, points[-1].ts, joined=joined)
                joined = True
                await self._write_all(chain([first], new))
        except BaseException as err:
            error = err
            raise
        finally:
            if entry.ranges:
                entry.count = stepper.steps + stepper.repeated
                await self.finish(copy, error)
            else:
                copy.abort()
        return entry if entry.ranges else None

    async def _write_all(self, points: Iterable[Point]) -> None:
        """Repeated values of some years do not fit into the memory at once."""
        rest = iter(points)
        while batch := list(islice(rest, BATCH)):
            self.check()
            await self._write(batch)

    # --- compare --------------------------------------------------------------

    async def compare(self, data: dict[str, Any]) -> dict[str, Any]:
        """Two curves, their difference and the factor that fits best."""
        entity_id = str(data["entity"])
        self._service.require_known(entity_id)
        start = _integer(data, "from") * 1_000_000
        end = _integer(data, "to") * 1_000_000 + 999_999
        if end <= start:
            raise InvalidSettings("„Von“ liegt nach „Bis“.")
        own = DatabaseSource(
            self._influx,
            self._service.settings.measurement(entity_id),
            str(data.get("field") or ""),
        )
        if other_id := str(data.get("other") or ""):
            self._service.require_known(other_id)
            other = DatabaseSource(
                self._influx, self._service.settings.measurement(other_id), ""
            )
        else:
            name = str(data.get("measurement") or "").strip()
            if not name:
                raise SourceError("Bitte wählen, womit verglichen wird.")
            other = DatabaseSource(
                self._client(data.get("connection") or {}),
                name,
                str(data.get("source_field") or ""),
            )
        seconds = max(10, -(-(end - start) // COMPARE_SLOTS // SECOND))
        charts, slots = [], []
        for source, title in ((own, "Diese"), (other, "Vergleich")):
            await source.open()
            if source.types.get(source.names[0]) not in ("float", "integer"):
                raise SourceError("Vergleichen geht nur mit Zahlen.")
            found = await source.influx.summary(
                source.measurement, source.names[:1], start, end
            )
            charts.append({"name": title, "points": found["chart"]})
            slots.append(await self._filled(source, start, end, seconds))
        ours, theirs = slots
        pairs = [(ts, ours[ts], theirs[ts]) for ts in sorted(ours.keys() & theirs.keys())]
        result: dict[str, Any] = {
            "from": start // 1_000_000,
            "to": end // 1_000_000,
            "charts": self.charts(charts),
            "measurement": other.measurement,
            "slot": seconds,
            "count": len(pairs),
            "difference": [(ts // 1_000_000, a - b) for ts, a, b in pairs],
        }
        if pairs:
            worst = max(pairs, key=lambda x: abs(x[1] - x[2]))
            result |= {
                "mean": sum(a - b for _, a, b in pairs) / len(pairs),
                "off": sum(abs(a - b) for _, a, b in pairs) / len(pairs),
                "worst": worst[1] - worst[2],
                "worst_at": worst[0] // 1_000_000,
                "fit": best_fit([(a, b) for _, a, b in pairs]),
            }
        return result

    async def _filled(
        self, source: DatabaseSource, start: int, end: int, seconds: int
    ) -> dict[int, float]:
        """Means per slot, a slot without a value has the last one."""
        influx, name, key = source.influx, source.measurement, source.names[0]
        found = await influx.means_and_last(name, key, start, end, seconds)
        slot = seconds * SECOND
        result: dict[int, float] = {}
        seen, last = await influx.point_before(name, start, key) or (start, None)
        for ts in range(start // slot * slot, end + 1, slot):
            if ts in found:
                result[ts], last = found[ts]
                seen = ts
            elif last is not None and ts - seen <= COMPARE_CARRY_NS:
                result[ts] = last
        return result

    # --- delete measurements ----------------------------------------------

    async def measurements(self) -> list[dict[str, Any]]:
        """Everything in the database, with the entity that writes there."""
        writers = {x.measurement: key for key, x in self._service.loggers.items()}
        newest = await self._service.find_foreign()
        copies = self.copies.visible()
        return sorted(
            (
                {
                    "name": name,
                    "last": str(ts),
                    "entity": writers.get(name),
                    "copy": name in copies,
                    # Somebody else writes, it is not unused
                    "foreign": name in self._service.foreign,
                    "keep": name in self._service.settings.keep,
                }
                for name, ts in newest.items()
            ),
            key=lambda x: (x["entity"] is not None, x["name"]),
        )

    def keep(self, name: str, on: bool) -> None:
        """Protect a measurement that somebody else writes."""
        settings = self._service.settings
        settings.keep = sorted(
            {*settings.keep, name} if on else {*settings.keep} - {name}
        )
        settings.save()

    async def _plan_drop(self, data: dict[str, Any]) -> list[tuple[str, int]]:
        names = list(dict.fromkeys(str(x) for x in data["names"]))
        if not names:
            raise NotPossible("Es ist keine Messreihe ausgewählt.")
        if kept := [name for name in names if name in self._service.settings.keep]:
            raise NotPossible(f"{kept[0]} ist mit „Behalten“ geschützt.")
        plan = []
        for name in names:
            types = await self._influx.fields(name)
            keys = [x for x in MAIN if x in types] or list(types)
            plan.append((name, await self._influx.count(name, keys, 0, 2**62)))
        return plan

    async def _preview_drop(self, data: dict[str, Any]) -> dict[str, Any]:
        plan = await self._plan_drop(data)
        count = sum(number for _, number in plan)
        free = shutil.disk_usage(self._data).free
        return {
            "count": count,
            "names": [
                {
                    "name": name,
                    "count": number,
                    "foreign": name in self._service.foreign,
                }
                for name, number in plan
            ],
            "space": count * BYTES_PER_POINT < free - SPACE_LEFT,
        }

    async def _run_drop(self, job: Job, data: dict[str, Any]) -> str:
        backup = bool(data.get("backup", True))
        plan = await self._plan_drop(data)
        job.total = sum(number for _, number in plan)
        if backup:
            self._space(job.total * BYTES_PER_POINT)
        writers = {x.measurement: key for key, x in self._service.loggers.items()}
        stopped = [writers[name] for name, _ in plan if name in writers]
        if data.get("stop"):
            for entity_id in stopped:
                await self._service.set_enabled(entity_id, False)
            if stopped:
                # The last values have to be in the database first
                await asyncio.sleep(2.5)
        group = f"drop-{time.time_ns()}"
        for name, number in plan:
            self.check()
            on = name in writers and not data.get("stop")
            if not backup:
                await self.patiently(self._influx.drop, name)
                self.copies.dropped(name, backup=False)
                job.done += number
                continue
            copy = self._service.journal.begin(name, "drop", group=group)
            job.entry = copy.entry.id
            error: BaseException | None = None
            try:
                async for points in self._influx.iter_points(name, 0, 2**62):
                    self.check()
                    await asyncio.to_thread(copy.add, points)
                    job.done += len(points)
                entry = copy.entry
                if entry.count:
                    copy.secure(entry.start, entry.end)
                    if on:
                        await self.patiently(
                            self._influx.delete_range, name, entry.start, entry.end
                        )
                    else:
                        await self.patiently(self._influx.drop, name)
            except BaseException as err:
                error = err
                raise
            finally:
                if copy.entry.ranges:
                    await self.finish(copy, error)
                else:
                    copy.abort()
            self.copies.dropped(name, backup=bool(copy.entry.ranges))
        many = f"{len(plan)} Messreihen" if len(plan) > 1 else plan[0][0]
        return f"{many} mit {_amount_of(job.total)} gelöscht."
