"""Connects Home Assistant, the rules, the buffer and InfluxDB."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
from copy import deepcopy
from datetime import UTC, datetime
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any

import aiohttp

from . import __version__
from .buffer import Buffer
from .ha import HomeAssistant, HomeAssistantError, to_ns
from .influx_v1 import Connection, InfluxError, InfluxV1
from .journal import Journal
from .lineproto import Point, single_line, to_line
from .rules import (
    FIELD_BOOL,
    FIELD_CHANGED_BY,
    FIELD_CORRECTED,
    FIELD_REPEATED,
    FIELD_STATE,
    FIELD_VALUE,
    MODE_ALL,
    NO_VALUE_STATES,
    SECOND,
    STATE_NUMBERS,
    STATE_PAIRS,
    EntityLogger,
    Sample,
    StateNumbers,
    pair_number,
    state_kind,
)
from .settings import InvalidSettings, Settings, clean_numbers, clean_rules
from .writer import Writer

_LOGGER = logging.getLogger(__name__)

STATUS_SENSOR = "sensor.influx_logger_last_write"
STATUS_INTERVAL = 300
# HA keeps 10 days of history by default
GAP_LIMIT_NS = 10 * 86_400 * SECOND
# Times from the history can differ from the original by one microsecond
JITTER_NS = 1500
# The recorder of HA commits every 5 seconds
GAP_DELAY = 12
HISTORY_RETRY = (10, 20, 40, 60)
# Limits for taking over the history of an entity
HISTORY_DAYS = 400
HISTORY_ROWS = 500_000
RECENT_SECONDS = 86_400
LIST_LIMIT = 100
_ENTITY_IDS = re.compile(r"\b[a-z0-9_]+\.[a-z0-9_]+\b")


class NotPossible(Exception):
    """The request can't be fulfilled, the text is shown to the user."""


class Service:
    """The running app."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        data: Path,
        ha_url: str,
        ha_token: str,
        memory_limit: int | None = None,
    ) -> None:
        self.settings = Settings(data / "settings.json")
        limit = {"limit": memory_limit} if memory_limit else {}
        self.buffer = Buffer(data / "buffer", **limit)
        self.journal = Journal(data / "undo")
        self.influx = InfluxV1(session, self.settings.connection)
        self.writer = Writer(self.influx, self.buffer, self._load_anchors)
        self.ha = HomeAssistant(
            session,
            ha_url,
            ha_token,
            self._ha_connected,
            self._ha_event,
            self._ha_disconnected,
        )
        self._session = session
        self.states: dict[str, dict[str, Any]] = {}
        self._registry: dict[str, dict[str, Any]] = {}
        self._registry_loaded = False
        self._devices: dict[str, dict[str, Any]] = {}
        self._areas: dict[str, dict[str, Any]] = {}
        self._floors: dict[str, dict[str, Any]] = {}
        self._label_lost = False
        # When the app stopped or was last seen running, for filling the gap
        self._stopped_file = data / "stopped"
        self._label_id: str | None = None
        self._users: dict[str, str] = {}
        self._triggers: OrderedDict[str, str] = OrderedDict()
        self.loggers: dict[str, EntityLogger] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._registry_task: asyncio.Task[None] | None = None
        self._edit_lock = asyncio.Lock()
        self._label_lock = asyncio.Lock()
        # Newest point per measurement at start, None until the database answers
        self._anchors: dict[str, int] | None = None
        self._anchors_ready = asyncio.Event()
        self._started = False
        self._app_start_gap = True
        self._status_sent = (0.0, "")

    # --- life cycle -------------------------------------------------------

    async def start(self) -> None:
        """Start all background work."""
        for entity_id, record in self.settings.entities.items():
            if record.get("on"):
                self.loggers[entity_id] = self._new_logger(entity_id)
        for job in (
            self.writer.run,
            self.ha.run,
            self._tick_loop,
            self._report_loop,
            self._status_loop,
        ):
            self._spawn(self._guard(job))

    async def stop(self) -> None:
        """Save everything, called when HA stops the app."""
        self._stopped_file.write_text(str(time.time_ns()), "utf-8")
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.buffer.in_memory and self.writer.connected:
            try:
                await asyncio.wait_for(self.writer.flush(), 5)
            except TimeoutError:
                _LOGGER.warning("InfluxDB did not answer in time while stopping")
        if self.buffer.in_memory:
            count = self.buffer.in_memory
            self.buffer.spill()
            _LOGGER.info("%s waiting values saved to disk", count)

    def _spawn(self, coroutine: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _guard(self, job: Any) -> None:
        """Keep a job alive, an unexpected error must not stop the recording."""
        while True:
            try:
                await job()
            except Exception:
                _LOGGER.exception("Unexpected error, %s starts again", job.__name__)
                await asyncio.sleep(5)

    # --- recording --------------------------------------------------------

    def _new_logger(self, entity_id: str) -> EntityLogger:
        return EntityLogger(
            entity_id,
            self.settings.measurement(entity_id),
            self.settings.rules(entity_id),
            self.settings.numbers(entity_id),
        )

    def _record(self, points: list[Point]) -> None:
        # Without a database there is nothing to wait for
        if points and self.settings.connection.complete:
            self.buffer.add([to_line(point) for point in points])

    def _sample(self, state: dict[str, Any], with_trigger: bool = False) -> Sample:
        return Sample(
            to_ns(state["last_updated"]),
            state["state"],
            state["attributes"],
            self._changed_by(state) if with_trigger else None,
        )

    def _changed_by(self, state: dict[str, Any]) -> str | None:
        context = state.get("context") or {}
        for key in ("id", "parent_id"):
            if (trigger := self._triggers.get(context.get(key) or "")) is not None:
                return trigger
        if (user_id := context.get("user_id")) is not None:
            return self._users.get(user_id)
        return None

    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(1 - time.time() % 1)
            changed = [x.numbers for x in self.loggers.values() if x.numbers.changed]
            if changed:
                for numbers in changed:
                    numbers.changed = False
                self.settings.save()
            if self.ha.connected:
                now = time.time_ns()
                for logger in self.loggers.values():
                    self._record(logger.on_tick(now))

    async def _report_loop(self) -> None:
        """Fetch unchanged reports for entities with "every received value"."""
        failing = False
        while True:
            await asyncio.sleep(1)
            wanted = [
                entity_id
                for entity_id, logger in self.loggers.items()
                if logger.rules.mode == MODE_ALL and entity_id in self.states
            ]
            if not wanted or not self.ha.connected:
                continue
            try:
                reports = await self.ha.last_reported(wanted)
            except HomeAssistantError as err:
                if not failing:
                    _LOGGER.warning("Unchanged values could not be read: %s", err)
                failing = True
                await asyncio.sleep(5)
                continue
            failing = False
            for entity_id, (updated, reported) in reports.items():
                state = self.states.get(entity_id)
                logger = self.loggers.get(entity_id)
                # A change arrives as an event, here only repetitions count
                if (
                    logger is None
                    or state is None
                    or reported <= updated
                    or to_ns(state["last_updated"]) != updated
                ):
                    continue
                sample = self._sample(state)
                sample.ts = reported
                self._record(logger.on_sample(sample))

    # --- Home Assistant ---------------------------------------------------

    def _ha_event(self, event: dict[str, Any]) -> None:
        data = event["data"]
        match event["event_type"]:
            case "state_changed":
                entity_id, state = data["entity_id"], data["new_state"]
                if state is None:
                    self.states.pop(entity_id, None)
                    if logger := self.loggers.get(entity_id):
                        logger.paused = True
                    return
                self.states[entity_id] = state
                if logger := self.loggers.get(entity_id):
                    self._record(logger.on_sample(self._sample(state, True)))
            case "automation_triggered" | "script_started":
                self._triggers[event["context"]["id"]] = data["entity_id"]
                while len(self._triggers) > 1000:
                    self._triggers.popitem(last=False)
            case kind if kind.endswith("_registry_updated"):
                if self._registry_task is None or self._registry_task.done():
                    self._registry_task = self._spawn(self._reload_registry())

    async def _reload_registry(self) -> None:
        # Marking many entities at once causes one event each
        await asyncio.sleep(0.5)
        self._registry_task = None
        try:
            await self._load_registry()
        except HomeAssistantError as err:
            _LOGGER.warning("Labels could not be read, the last state stays: %s", err)

    async def _ha_connected(self) -> None:
        states = {s["entity_id"]: s for s in await self.ha.command("get_states")}
        try:
            users = await self.ha.command("config/auth/list")
            self._users = {user["id"]: single_line(user["name"] or "") for user in users}
        except HomeAssistantError as err:
            _LOGGER.warning("User names could not be read: %s", err)
        first = not self._started
        # State of the rules before the connection was lost
        before = {key: logger.clone() for key, logger in self.loggers.items()}
        for entity_id, state in self.states.items():
            # An event can overtake the complete list
            if entity_id in states and to_ns(state["last_updated"]) > to_ns(
                states[entity_id]["last_updated"]
            ):
                states[entity_id] = state
        self.states = states
        for entity_id, logger in self.loggers.items():
            if (state := states.get(entity_id)) is None:
                logger.paused = True
            elif first:
                logger.prime(self._sample(state))
            else:
                self._record(logger.on_sample(self._sample(state)))
        self._started = True
        try:
            await self._load_registry()
        except HomeAssistantError as err:
            _LOGGER.warning("Labels could not be read, the last state stays: %s", err)
        present = {
            key: to_ns(states[key]["last_updated"]) for key in before if key in states
        }
        self._spawn(self._fill_gap(before, present, time.time_ns(), first))

    def _ha_disconnected(self) -> None:
        for logger in self.loggers.values():
            logger.paused = True

    async def _load_registry(self) -> None:
        async with self._label_lock:
            entries = await self.ha.command("config/entity_registry/list")
            labels = await self.ha.command("config/label_registry/list")
            await self._load_places()
            self._apply_registry(entries, labels)

    async def _load_places(self) -> None:
        """Device, area and floor names, only for the display."""
        try:
            devices, areas, floors = [
                await self.ha.command(f"config/{kind}_registry/list")
                for kind in ("device", "area", "floor")
            ]
        except HomeAssistantError as err:
            _LOGGER.warning("Devices and areas could not be read: %s", err)
            return
        self._devices = {device["id"]: device for device in devices}
        self._areas = {area["area_id"]: area for area in areas}
        self._floors = {floor["floor_id"]: floor for floor in floors}

    def _place(self, entity_id: str) -> dict[str, Any]:
        entry = self._registry.get(entity_id, {})
        device = self._devices.get(entry.get("device_id"), {})
        area = self._areas.get(entry.get("area_id") or device.get("area_id"), {})
        floor = self._floors.get(area.get("floor_id"), {})
        return {
            "device": device.get("name_by_user") or device.get("name") or "",
            "area": area.get("name") or "",
            "floor": floor.get("name") or "",
            "level": floor.get("level"),
        }

    def _find_label(self, labels: list[dict[str, Any]]) -> str | None:
        """The label by its id, so that renaming it in HA switches nothing off."""
        settings = self.settings
        found = next((x for x in labels if x["label_id"] == settings.label_id), None)
        if found is None:
            wanted = settings.label.casefold()
            found = next((x for x in labels if x["name"].casefold() == wanted), None)
        if found and (settings.label_id, settings.label) != (
            found["label_id"],
            found["name"],
        ):
            settings.label_id, settings.label = found["label_id"], found["name"]
            settings.save()
        self._label_lost = found is None and settings.label_id is not None
        return found["label_id"] if found else None

    def _apply_registry(
        self, entries: list[dict[str, Any]], labels: list[dict[str, Any]]
    ) -> None:
        self._label_id = self._find_label(labels)
        self._registry = {entry["entity_id"]: entry for entry in entries}
        changed = self._follow_renames()
        for entry in entries:
            on = self._label_id is not None and self._label_id in entry["labels"]
            record = self.settings.entities.get(entry["entity_id"], {})
            if on != bool(record.get("on")):
                self._set_on(entry["entity_id"], on, recent=self._registry_loaded)
                changed = True
        for entity_id, record in self.settings.entities.items():
            # Deleted from HA, only entities without a unique id stay without entry
            if (
                record.get("on")
                and not record.get("manual")
                and entity_id not in self._registry
            ):
                self._set_on(entity_id, False)
                changed = True
        self._registry_loaded = True
        if changed:
            self.settings.save()

    def _follow_renames(self) -> bool:
        by_id = {entry["id"]: entry["entity_id"] for entry in self._registry.values()}
        changed = False
        for old, record in list(self.settings.entities.items()):
            new = by_id.get(record.get("reg_id", ""))
            if new is None or new == old:
                continue
            _LOGGER.info("%s was renamed to %s", old, new)
            del self.settings.entities[old]
            had_alias = bool(record.get("measurement"))
            record.setdefault("measurement", old)
            if record["measurement"] == new:
                # Renamed back
                del record["measurement"]
                record.pop("renamed_from", None)
            elif not had_alias:
                record["renamed_from"] = old
            self.settings.entities[new] = record
            if logger := self.loggers.pop(old, None):
                logger.entity_id = new
                logger.configure(self.settings.measurement(new), self.settings.rules(new))
                self.loggers[new] = logger
                if state := self.states.get(new):
                    self._record(logger.on_sample(self._sample(state)))
            changed = True
        return changed

    def _set_on(self, entity_id: str, on: bool, recent: bool = True) -> None:
        record = self.settings.entity(entity_id)
        record["on"] = on
        if entry := self._registry.get(entity_id):
            record["reg_id"] = entry["id"]
        if not on:
            self.loggers.pop(entity_id, None)
            return
        record["since"] = time.time() if recent else 0
        logger = self.loggers[entity_id] = self._new_logger(entity_id)
        if state := self.states.get(entity_id):
            self._record(logger.start(self._sample(state), time.time_ns()))

    # --- gaps -------------------------------------------------------------

    def _last_seen(self, newest: int) -> int:
        """Until when the app was certainly running before this start.

        The newest point in the database is no proof, HA's own integration can
        write there as well.
        """
        times = []
        with contextlib.suppress(OSError, ValueError):
            times.append(int(self._stopped_file.read_text("utf-8")))
            self._stopped_file.unlink()
        with contextlib.suppress(KeyError, ValueError):
            times.append(to_ns(self.states[STATUS_SENSOR]["state"]))
        return min(newest, max(times) if times else newest - 6 * 3600 * SECOND)

    async def _load_anchors(self) -> None:
        measurements = [logger.measurement for logger in self.loggers.values()]
        since = time.time_ns() - GAP_LIMIT_NS
        self._anchors = await self.influx.last_times(measurements, since)
        self._anchors_ready.set()

    async def _fill_gap(
        self,
        before: dict[str, EntityLogger],
        present: dict[str, int],
        until: int,
        first: bool,
    ) -> None:
        """Fetch values from the HA history that were missed meanwhile."""
        if first:
            await self._anchors_ready.wait()
            anchors = {
                key: min(until, self._anchors.get(logger.measurement, 0))
                for key, logger in before.items()
            }
        else:
            anchors = {key: logger.seen_ts for key, logger in before.items()}
        # Entities without any point have no gap, only their present state counts
        known = [ts for ts in anchors.values() if ts]
        if not known:
            if first:
                for entity_id in before:
                    self._write_present(entity_id, 0)
            return
        await asyncio.sleep(max(0, GAP_DELAY - (time.time_ns() - until) / SECOND))
        seen = self._last_seen(max(known)) if first else max(known)
        start = max(seen - 60 * SECOND, until - GAP_LIMIT_NS)
        start_iso = datetime.fromtimestamp(start / SECOND, UTC).isoformat()
        history = await self._history([k for k, ts in anchors.items() if ts], start_iso)
        count = 0
        for entity_id, logger in before.items():
            if entity_id not in self.loggers:
                continue
            anchor = anchors[entity_id]
            touched = self.journal.touched(logger.measurement, anchor)
            edited = {ts + shift for ts in touched for shift in (-1000, 0, 1000)}
            logger.seen_ts = anchor
            if first:
                # The rules start fresh, the state before the gap is unknown
                logger.last = logger.current = None
            points: list[Point] = []
            baseline: Sample | None = None
            for row in history.get(entity_id, []):
                moment = row.get("lu", row.get("lc"))
                ts = round(moment * 1_000_000) * 1000
                if abs(ts - present.get(entity_id, 0)) < JITTER_NS:
                    ts = present[entity_id]
                sample = Sample(ts, row["s"], row.get("a", {}))
                if first and ts <= anchor + JITTER_NS:
                    baseline = sample
                elif anchor + JITTER_NS < ts < until:
                    if baseline:
                        # The state before the gap, for minimum difference and steps
                        logger.prime(baseline)
                        baseline = None
                    points += logger.on_sample(sample)
            points = [p for p in points if p.ts > anchor and p.ts not in edited]
            self._record(points)
            count += len(points)
            if first:
                newest = max((p.ts for p in points), default=anchor)
                self._write_present(entity_id, newest, edited)
        if count:
            _LOGGER.info("%s values filled in from the HA history", count)

    async def adopt_history(self, entity_id: str, write: bool) -> dict[str, Any]:
        """Take over what HA recorded before the entity was switched on.

        Only the time between the switching on and the last point before it is
        filled, so nothing that exists is touched.
        """
        self._require_known(entity_id)
        record = self.settings.entities.get(entity_id, {})
        nothing = {"count": 0, "start": None, "end": None}
        if not record.get("on"):
            return nothing
        name = self.settings.measurement(entity_id)
        since = int(record.get("since", 0) * SECOND)
        first = await self.influx.neighbour(name, since, before=False)
        if first is None:
            return nothing
        before = await self.influx.neighbour(name, first, before=True) or 0
        rows = await self._history_before(entity_id, before, first)
        # Without writing, new texts must not get a number yet
        numbers = self.settings.numbers(entity_id)
        if not write:
            numbers = StateNumbers(deepcopy(record))
        logger = EntityLogger(entity_id, name, self.settings.rules(entity_id), numbers)
        edited = self.journal.touched(name, before)
        points = [
            point
            for ts, row in rows
            for point in logger.on_sample(Sample(ts, row["s"], row.get("a", {})))
            if before + JITTER_NS < point.ts < first - JITTER_NS
            and point.ts not in edited
        ]
        if write:
            for i in range(0, len(points), 5000):
                await self.writer.send([to_line(p) for p in points[i : i + 5000]])
        if not points:
            return nothing
        return {
            "count": len(points),
            "start": str(points[0].ts),
            "end": str(points[-1].ts),
        }

    async def _history_before(
        self, entity_id: str, start: int, end: int
    ) -> list[tuple[int, dict[str, Any]]]:
        """Recorded states of a period, day by day to keep the answers small."""
        day = 86_400 * SECOND
        rows: list[tuple[int, dict[str, Any]]] = []
        start = max(start, end - HISTORY_DAYS * day)
        while end > start and len(rows) < HISTORY_ROWS:
            begin = max(start, end - day)
            times = [
                datetime.fromtimestamp(ts / SECOND, UTC).isoformat()
                for ts in (begin, end)
            ]
            found = (await self.ha.history([entity_id], *times)).get(entity_id, [])
            rows[:0] = [
                (round(row.get("lu", row.get("lc")) * 1_000_000) * 1000, row)
                for row in found
            ]
            end = begin
        return rows

    async def _history(
        self, entity_ids: list[str], start_iso: str
    ) -> dict[str, list[dict[str, Any]]]:
        for delay in (*HISTORY_RETRY, None):
            while not self.ha.connected:  # noqa: ASYNC110
                await asyncio.sleep(1)
            try:
                return await self.ha.history(entity_ids, start_iso)
            except HomeAssistantError as err:
                if delay is None:
                    # The history integration can be switched off
                    _LOGGER.warning(
                        "Gap could not be filled from the HA history: %s", err
                    )
                    break
            # HA has just started, or the connection was lost once more
            await asyncio.sleep(delay)
        return {}

    def _write_present(
        self, entity_id: str, newer_than: int, edited: set[int] | None = None
    ) -> None:
        """Write the present state if it is newer, for entities without history."""
        logger = self.loggers.get(entity_id)
        if logger is None or logger.last is None:
            return
        reading = logger.last
        if reading.ts > newer_than + JITTER_NS and reading.ts not in (edited or ()):
            self._record(
                [
                    Point(
                        logger.measurement, reading.tags, dict(reading.fields), reading.ts
                    )
                ]
            )

    # --- status -----------------------------------------------------------

    async def _status_loop(self) -> None:
        """Publish the time of the last write as a sensor in HA."""
        while True:
            await asyncio.sleep(5)
            self.journal.purge()
            if not self.ha.connected or self.writer.last_write is None:
                continue
            sent, connection = self._status_sent
            present = "on" if self.writer.connected else "off"
            if time.time() - sent < STATUS_INTERVAL and present == connection:
                continue
            moment = datetime.fromtimestamp(int(self.writer.last_write), UTC)
            try:
                await self.ha.set_state(
                    STATUS_SENSOR,
                    moment.isoformat(),
                    {
                        "friendly_name": "Influx Logger letzter Schreibvorgang",
                        "device_class": "timestamp",
                        "icon": "mdi:database-clock",
                        "connected": bool(self.writer.connected),
                        "buffered": self.buffer.in_memory + self.buffer.on_disk,
                    },
                )
            except HomeAssistantError as err:
                _LOGGER.warning("Status sensor could not be updated: %s", err)
            self._status_sent = (time.time(), present)

    def status(self) -> dict[str, Any]:
        """Everything for the status page."""
        writer = self.writer
        return {
            "version": __version__,
            # The host name is the slug of the app, needed for direct links
            "slug": os.environ.get("HOSTNAME", "").replace("-", "_"),
            "configured": self.settings.connection.complete,
            "influx": {
                "connected": writer.connected,
                "version": self.influx.version,
                "error": writer.error,
                "down_since": writer.down_since,
                "next_try": writer.next_try,
                "last_write": writer.last_write,
            },
            "ha": {"connected": self.ha.connected, "error": self.ha.error},
            "buffer": {
                "memory": self.buffer.in_memory,
                "limit": self.buffer.limit,
                "disk": self.buffer.on_disk,
                "dropped": self.buffer.dropped,
            },
            "recording": len(self.loggers),
            "label_lost": self.settings.label if self._label_lost else None,
            "rejections": [
                {"measurement": name, "at": at, "text": reason}
                for name, (at, reason) in sorted(
                    writer.rejections.items(), key=lambda x: -x[1][0]
                )
            ],
        }

    # --- requests of the UI -----------------------------------------------

    def _require_known(self, entity_id: str) -> None:
        if (
            entity_id not in self.states
            and entity_id not in self._registry
            and entity_id not in self.settings.entities
        ):
            raise NotPossible("Diese Entität gibt es in Home Assistant nicht.")

    def entities(self) -> list[dict[str, Any]]:
        """All entities, recently marked ones first."""
        result = []
        known = set(self.states) | {
            key for key, record in self.settings.entities.items() if record.get("on")
        }
        limit = time.time() - RECENT_SECONDS
        for entity_id in known:
            state = self.states.get(entity_id, {})
            attributes = state.get("attributes", {})
            record = self.settings.entities.get(entity_id, {})
            result.append(
                {
                    "id": entity_id,
                    "name": str(attributes.get("friendly_name") or entity_id),
                    "state": state.get("state", "unavailable"),
                    "unit": attributes.get("unit_of_measurement"),
                    "device_class": attributes.get("device_class"),
                    "on": bool(record.get("on")),
                    "renamed": bool(record.get("renamed_from")),
                    "rules": record.get("rules", {}),
                    **self._place(entity_id),
                    "recent": record.get("since", 0)
                    if record.get("on") and record.get("since", 0) > limit
                    else 0,
                }
            )
        result.sort(key=lambda e: (-e["recent"], e["name"].casefold(), e["id"]))
        return result

    def entity(self, entity_id: str) -> dict[str, Any]:
        """Details of one entity."""
        self._require_known(entity_id)
        record = self.settings.entities.get(entity_id, {})
        attributes = self.states.get(entity_id, {}).get("attributes", {})
        logger = self.loggers.get(entity_id)
        selected = record.get("rules", {}).get("attributes", [])
        names = {k for k in attributes if k not in ("friendly_name", "device_name")}
        if isinstance(selected, list):
            names |= set(selected)
        # On a copy, looking at an entity must not assign any numbers
        copy = deepcopy(record)
        preview = EntityLogger(
            entity_id,
            self.settings.measurement(entity_id),
            self.settings.rules(entity_id),
            StateNumbers(copy),
        )
        state = self.states.get(entity_id)
        written = preview.preview(self._sample(state)) if state else {}
        return {
            "id": entity_id,
            "name": str(attributes.get("friendly_name") or entity_id),
            **self._place(entity_id),
            "state": state["state"] if state else "unavailable",
            "unit": attributes.get("unit_of_measurement"),
            "device_class": attributes.get("device_class"),
            "kind": state_kind(state["state"])
            if state and state["state"] not in NO_VALUE_STATES
            else None,
            "written": written,
            "numbers": copy.get("numbers", {}),
            "free_text": bool(copy.get("free_text")),
            "on": bool(record.get("on")),
            "has_label": entity_id in self._registry,
            "measurement": self.settings.measurement(entity_id),
            "renamed_from": record.get("renamed_from"),
            "rules": record.get("rules", {}),
            "defaults": self.settings.defaults,
            "attributes": [
                {"name": name, "value": _readable(attributes.get(name))}
                for name in sorted(names)
            ],
            "rejected": logger.rejected if logger else 0,
            "last_change": str(logger.last_change_ts)
            if logger and logger.last_change_ts
            else None,
        }

    async def set_enabled(self, entity_id: str, on: bool) -> None:
        """Switch in the app: sets or removes the label in HA."""
        self._require_known(entity_id)
        async with self._label_lock:
            if entity_id not in self._registry:
                # Entities without unique id can't have a label
                self.settings.entity(entity_id)["manual"] = True
                if on != bool(self.settings.entity(entity_id).get("on")):
                    self._set_on(entity_id, on)
                self.settings.save()
                return
            if on and self._label_id is None:
                label = await self.ha.command(
                    "config/label_registry/create",
                    name=self.settings.label,
                    icon="mdi:database-arrow-right",
                    description="Wird von Influx Logger aufgezeichnet",
                )
                self._label_id = self.settings.label_id = label["label_id"]
                self._label_lost = False
            entry = await self.ha.command(
                "config/entity_registry/get", entity_id=entity_id
            )
            labels = set(entry["labels"])
            if on:
                labels.add(self._label_id)
            else:
                labels.discard(self._label_id)
            if labels != set(entry["labels"]):
                await self.ha.command(
                    "config/entity_registry/update",
                    entity_id=entity_id,
                    labels=sorted(labels),
                )
                self._registry[entity_id]["labels"] = sorted(labels)
            record = self.settings.entity(entity_id)
            record.pop("manual", None)
            if on != bool(record.get("on")):
                self._set_on(entity_id, on)
                self.settings.save()

    async def enable_list(self, text: str) -> dict[str, Any]:
        """Switch on all entities found in a pasted list."""
        found = list(dict.fromkeys(_ENTITY_IDS.findall(text)))
        unknown = [e for e in found if e not in self.states and e not in self._registry]
        done = 0
        for entity_id in found:
            if entity_id in unknown:
                continue
            if not self.settings.entities.get(entity_id, {}).get("on"):
                await self.set_enabled(entity_id, True)
                done += 1
        return {"found": len(found), "enabled": done, "unknown": unknown}

    def update_entity(self, entity_id: str, data: dict[str, Any]) -> None:
        """Store the options of an entity, valid immediately."""
        self._require_known(entity_id)
        rules = clean_rules(data.get("rules", {}))
        rules.pop("store_switch", None)
        numbers = clean_numbers(data["numbers"]) if "numbers" in data else None
        name = str(data.get("measurement") or "").strip() or entity_id
        if "\n" in name or len(name) > 200:
            raise InvalidSettings("Dieser Name geht in InfluxDB nicht.")
        for other in self.loggers.values():
            if other.entity_id != entity_id and other.measurement == name:
                raise InvalidSettings(
                    f"Unter diesem Namen wird schon {other.entity_id} aufgezeichnet."
                )
        record = self.settings.entity(entity_id)
        record["rules"] = rules
        if numbers is not None:
            record["numbers"] = numbers
        if name == entity_id:
            record.pop("measurement", None)
            record.pop("renamed_from", None)
        else:
            record["measurement"] = name
        self._reconfigure(entity_id)
        self.settings.save()

    def resolve_rename(self, entity_id: str, keep: bool) -> None:
        """Answer to the question after a rename."""
        record = self.settings.entity(entity_id)
        record.pop("renamed_from", None)
        if not keep:
            record.pop("measurement", None)
        self._reconfigure(entity_id)
        self.settings.save()

    def _reconfigure(self, entity_id: str) -> None:
        if logger := self.loggers.get(entity_id):
            logger.configure(
                self.settings.measurement(entity_id), self.settings.rules(entity_id)
            )
            if self.ha.connected and (state := self.states.get(entity_id)):
                self._record(logger.adopt(self._sample(state), time.time_ns()))

    def global_settings(self) -> dict[str, Any]:
        """Defaults and database access, without the password."""
        connection = self.settings.connection
        return {
            "defaults": self.settings.defaults,
            "label": self.settings.label,
            "connection": {
                "url": connection.url,
                "database": connection.database,
                "username": connection.username,
                "has_password": bool(connection.password),
            },
        }

    def update_defaults(self, data: dict[str, Any]) -> None:
        """Store the defaults."""
        defaults = clean_rules(data)
        # Only on/off has a default, numbers must not turn into text by accident
        defaults.pop("store", None)
        self.settings.defaults = defaults
        for entity_id in self.loggers:
            self._reconfigure(entity_id)
        self.settings.save()

    async def update_label(self, name: str) -> None:
        """Use another label."""
        name = name.strip()
        if not name or len(name) > 60:
            raise InvalidSettings("Bitte einen Namen für das Label eingeben.")
        async with self._label_lock:
            labels = await self.ha.command("config/label_registry/list")
            known = next(
                (x for x in labels if x["name"].casefold() == name.casefold()), None
            )
            if known is None and self._label_id is not None:
                # A new name for the present label, nothing is switched off
                await self.ha.command(
                    "config/label_registry/update", label_id=self._label_id, name=name
                )
                self.settings.label_id = self._label_id
            else:
                self.settings.label_id = known["label_id"] if known else None
            self.settings.label = name
            self.settings.save()
        await self._load_registry()

    def _connection(self, data: dict[str, Any]) -> Connection:
        old = self.settings.connection
        url = str(data.get("url") or "").strip().rstrip("/")
        if url and not re.match(r"^https?://", url):
            url = "http://" + url
        if url and not re.match(r"^https?://[^/\s@]+(/\S*)?$", url):
            raise InvalidSettings("Die Adresse ist ungültig.")
        if url and re.match(r"^http://[^/:]+$", url):
            url += ":8086"
        password = data.get("password")
        username = str(data.get("username") or "").strip()
        if not password and username:
            # Never send the stored password to a different server
            if old.password and url != old.url:
                raise InvalidSettings(
                    "Bitte das Passwort für die neue Adresse noch einmal eingeben."
                )
            password = old.password
        return Connection(
            url,
            str(data.get("database") or "").strip(),
            username,
            str(password or "") if username else "",
        )

    async def test_connection(
        self, data: dict[str, Any], create: bool = False
    ) -> dict[str, Any]:
        """Try the entered access without storing it."""
        connection = self._connection(data)
        if not connection.complete:
            raise InvalidSettings("Bitte Adresse und Datenbank eingeben.")
        client = InfluxV1(self._session, connection)
        if create:
            await client.create_database()
        exists = await client.check()
        return {"exists": exists, "version": client.version}

    async def update_connection(self, data: dict[str, Any]) -> None:
        """Use another database from now on."""
        connection = self._connection(data)
        started = connection.complete and not self.settings.connection.complete
        self.settings.connection = connection
        self.influx.connection = connection
        self.settings.save()
        self.writer.connected = None
        self.writer.forget_rejections()
        if started:
            for entity_id, logger in self.loggers.items():
                if state := self.states.get(entity_id):
                    self._record(logger.start(self._sample(state), time.time_ns()))
        self.writer.retry_now()

    # --- values -----------------------------------------------------------

    async def values(self, entity_id: str, start: int, end: int) -> dict[str, Any]:
        """Chart, first and last value and the newest points of a range."""
        self._require_known(entity_id)
        name = self.settings.measurement(entity_id)
        summary = await self.influx.summary(name, start, end)
        points: list[Point] = []
        if summary["count"]:
            points = await self.influx.points(name, start, end, LIST_LIMIT, True)
        chart = summary.pop("chart")
        for key in ("first", "last"):
            if summary[key]:
                summary[key]["t"] = str(summary[key]["t"])
        return {
            "measurement": name,
            "summary": summary,
            # Milliseconds are enough for drawing
            "chart": [[ts // 1_000_000, value] for ts, value in chart],
            "points": [self._describe(point) for point in points],
            "journal": self.journal.list(name),
        }

    @staticmethod
    def _describe(point: Point) -> dict[str, Any]:
        fields = point.fields
        if fields.get(FIELD_CORRECTED):
            kind = "korrigiert"
        elif fields.get(FIELD_CHANGED_BY):
            kind = f"durch {fields[FIELD_CHANGED_BY]}"
        elif fields.get(FIELD_REPEATED):
            kind = "wiederholt"
        elif point.tags.get("source"):
            kind = f"aus {point.tags['source']}"
        else:
            kind = ""
        internal = {FIELD_VALUE, FIELD_STATE, FIELD_BOOL, FIELD_CHANGED_BY}
        internal |= {FIELD_REPEATED, FIELD_CORRECTED}
        return {
            "time": str(point.ts),
            "tags": point.tags,
            "value": int(fields[FIELD_BOOL])
            if FIELD_BOOL in fields
            else fields.get(FIELD_VALUE),
            "state": fields.get(FIELD_STATE),
            "kind": kind,
            "extra": {k: v for k, v in fields.items() if k not in internal},
        }

    async def _find(
        self, measurement: str, targets: list[tuple[int, dict[str, str]]]
    ) -> list[Point]:
        found = []
        for ts in sorted({ts for ts, _ in targets}):
            for point in await self.influx.points(measurement, ts, ts):
                if (ts, point.tags) in targets:
                    found.append(point)
        return found

    async def delete_points(
        self, entity_id: str, targets: list[tuple[int, dict[str, str]]]
    ) -> dict[str, Any]:
        """Delete single points, a copy is kept for undo."""
        self._require_known(entity_id)
        name = self.settings.measurement(entity_id)
        async with self._edit_lock:
            points = await self._find(name, targets)
            if not points:
                raise NotPossible("Diese Werte gibt es nicht mehr.")
            copy = self.journal.begin(name, "delete")
            copy.add(points)
            entry = copy.commit()
            await self.influx.delete_points(name, [(p.ts, p.tags) for p in points])
        return {"count": entry.count}

    async def delete_range(self, entity_id: str, start: int, end: int) -> dict[str, Any]:
        """Delete all points of a range, a copy is kept for undo."""
        self._require_known(entity_id)
        name = self.settings.measurement(entity_id)
        async with self._edit_lock:
            copy = self.journal.begin(name, "delete")
            count = 0
            try:
                async for points in self.influx.iter_points(name, start, end):
                    copy.add(points)
                    count += len(points)
            except BaseException:
                copy.abort()
                raise
            if not count:
                copy.abort()
                raise NotPossible("In diesem Zeitraum gibt es keine Werte.")
            copy.commit()
            await self.influx.delete_range(name, start, end)
        return {"count": count}

    async def correct(
        self, entity_id: str, ts: int, tags: dict[str, str], text: str
    ) -> None:
        """Overwrite one value, time and tags stay."""
        self._require_known(entity_id)
        name = self.settings.measurement(entity_id)
        async with self._edit_lock:
            points = await self._find(name, [(ts, tags)])
            if not points:
                raise NotPossible("Diesen Wert gibt es nicht mehr.")
            point = points[0]
            known = self.settings.entities.get(entity_id, {}).get("numbers", {})
            fields = corrected_fields(point.fields, text, known)
            copy = self.journal.begin(name, "correct")
            copy.add([point])
            copy.commit()
            fields[FIELD_CORRECTED] = True
            await self.influx.write(
                [to_line(Point(name, point.tags, fields, ts, point.int_fields))]
            )

    async def undo(self, entity_id: str, entry_id: str) -> dict[str, Any]:
        """Restore the points of an intervention."""
        name = self.settings.measurement(entity_id)
        async with self._edit_lock:
            entry = self.journal.get(entry_id)
            if entry is None or entry.measurement != name:
                raise NotPossible("Dieser Eingriff lässt sich nicht mehr zurücknehmen.")
            points = await asyncio.to_thread(self.journal.points, entry)
            if entry.action == "correct":
                # Removes the mark of the correction as well
                await self.influx.delete_points(name, [(p.ts, p.tags) for p in points])
            for i in range(0, len(points), 5000):
                await self.influx.write([to_line(p) for p in points[i : i + 5000]])
            self.journal.remove(entry_id)
        return {"count": len(points)}


def _readable(value: Any) -> Any:
    """Attribute value for the display."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 300 else text[:300] + "…"


def corrected_fields(
    fields: dict[str, Any], text: str, numbers: dict[str, float | None] | None = None
) -> dict[str, Any]:
    """New fields for a corrected value, state and number stay consistent."""
    text = single_line(text.strip())
    if not text or text in NO_VALUE_STATES:
        raise InvalidSettings("Bitte einen Wert eingeben.")
    try:
        number: float | None = float(text.replace(",", "."))
    except ValueError:
        number = None
    if number is not None and not abs(number) < float("inf"):
        raise InvalidSettings("Bitte eine Zahl eingeben.")
    if FIELD_BOOL in fields:
        value = number if number is not None else pair_number(text)
        if value not in (0, 1):
            raise InvalidSettings("Möglich sind 1 oder 0.")
        return {FIELD_BOOL: bool(value)}
    state = fields.get(FIELD_STATE)
    if state is None:
        if number is None:
            raise InvalidSettings("Bitte eine Zahl eingeben.")
        return {FIELD_VALUE: number}
    if FIELD_VALUE not in fields:
        return {FIELD_STATE: text}
    # Text with its number: one determines the other
    possible: dict[str, float] = {}
    pair = next((p for p in STATE_PAIRS if state.lower() in p), None)
    if pair is None and not numbers:
        pair = STATE_PAIRS[0]
    for name in pair or ():
        possible[name] = STATE_NUMBERS[name]
    for name, assigned in (numbers or {}).items():
        if assigned is not None:
            possible.setdefault(name, assigned)
    possible.setdefault(state, fields[FIELD_VALUE])
    if text not in possible and number is not None:
        text = next((name for name, n in possible.items() if n == number), text)
    if text not in possible:
        choice = ", ".join(f"{n:g} ({name})" for name, n in possible.items())
        raise InvalidSettings(f"Möglich sind {choice}.")
    return {FIELD_STATE: text, FIELD_VALUE: float(possible[text])}


__all__ = ["InfluxError", "InvalidSettings", "NotPossible", "Service"]
