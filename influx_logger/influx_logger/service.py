"""Connects Home Assistant, the rules, the buffer and InfluxDB."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterator
import contextlib
from copy import deepcopy
from dataclasses import replace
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
from .care import Care
from .errors import NotPossible
from .guard import is_counter
from .ha import HomeAssistant, HomeAssistantError, to_ns
from .held import Held
from .influx_v1 import Connection, InfluxError, InfluxV1, ident
from .influx_v1 import text as quoted
from .journal import INTERRUPTED, Entry, Journal
from .lineproto import Point, single_line, to_line
from .overview import Overview
from .rules import (
    FIELD_BOOL,
    FIELD_CHANGED_BY,
    FIELD_CORRECTED,
    FIELD_REPEATED,
    FIELD_STATE,
    FIELD_VALUE,
    MILLISECOND,
    MODE_ALL,
    NO_VALUE_STATES,
    SECOND,
    STATE_NUMBERS,
    STATE_PAIRS,
    STORE_TEXT,
    STORE_TIME,
    TWO_STATE_DOMAINS,
    EntityLogger,
    Sample,
    StateNumbers,
    build_tags,
    entity_kind,
    pair_number,
    unix_time,
)
from .settings import InvalidSettings, Settings, clean_numbers, clean_rules
from .sizes import Sizes
from .stats import Stats
from .writer import Writer

_LOGGER = logging.getLogger(__name__)

STATUS_SENSOR = "sensor.influx_logger_last_write"
PROBLEM_SENSOR = "binary_sensor.influx_logger_problem"
STATUS_INTERVAL = 300
# A short restart of the database is no problem
DOWN_SECONDS = 60
# Entities that are unavailable for longer are mentioned on the status page
UNAVAILABLE_HOURS = 24
WATCH_SECONDS = 60
# Look again which measurements get values from somebody else
FOREIGN_SECONDS = 300
# Values that were on their way when an entity was switched off
OWN_SECONDS = 10
SPARK_SECONDS = 300
SPARK_SLOT = 1800
SIZE_SECONDS = 3600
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
MOST_LISTED = 2000
# More points than this are deleted as a range
SINGLE_DELETES = 200
WRITE_BATCH = 5000
# Counters of written values are kept this long
COUNT_DAYS = 31
FACTS_SECONDS = 60
# Fields of the value itself, everything else is an attribute
MAIN_FIELDS = (FIELD_VALUE, FIELD_BOOL, FIELD_STATE)
INTERNAL_FIELDS = {
    *MAIN_FIELDS, FIELD_CHANGED_BY, FIELD_REPEATED, FIELD_CORRECTED,
    # Names of version 0.1.0
    "repeated", "corrected",
}  # fmt: skip
# Attributes that describe an entity but are no measured values
COMMON_ATTRIBUTES = {
    "access_token", "app_id", "assumed_state", "attribution", "auto_update",
    "available_modes", "code_arm_required", "code_format", "device_class",
    "device_name", "display_precision", "editable", "effect_list", "entity_id",
    "entity_picture", "event_types", "fan_modes", "force_update", "friendly_name",
    "hvac_modes", "icon", "id", "initial", "is_volume_muted", "last_reset",
    "last_triggered", "max", "max_color_temp_kelvin", "max_humidity", "max_mireds",
    "max_temp", "min", "min_color_temp_kelvin", "min_humidity", "min_mireds",
    "min_temp", "mode", "operation_list", "options", "pattern", "percentage_step",
    "precision", "preset_modes", "release_summary", "release_url", "restored",
    "sound_mode_list", "source_list", "state_class", "step",
    "suggested_display_precision",
    "supported_color_modes", "supported_features", "swing_horizontal_modes",
    "swing_modes", "target_temp_step", "temperature_unit", "title",
    "unit_of_measurement", "video_url",
}  # fmt: skip
# Technical ones that only some domains or integrations have
DOMAIN_ATTRIBUTES = {
    "update": {
        "in_progress", "installed_version", "latest_version", "skipped_version",
        "update_percentage",
    },
}  # fmt: skip
# KNX: address of the last sender and number of telegrams
PLATFORM_ATTRIBUTES = {"knx": {"source", "counter"}}
_ENTITY_IDS = re.compile(r"\b[a-z0-9_]+\.[a-z0-9_]+\b")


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
        self.overview = Overview(data / "overview")
        self.influx = InfluxV1(session, self.settings.connection, self.overview)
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
        # Interventions in the database, one after the other
        self.edit_lock = asyncio.Lock()
        self.care = Care(self, data)
        self.held = Held(data / "held.json")
        self.stats = Stats(data / "stats.json")
        self.sizes = Sizes(data / "sizes.json")
        # Work that nobody has ordered: {key: text}
        self._background: dict[int, str] = {}
        self._sparks: tuple[float, dict[str, Any]] = (0.0, {})
        self._size_at = 0.0
        # Entities that sent nothing for longer than allowed: {id: seconds}
        self._silent: dict[str, float] = {}
        self._problem_sent = (0.0, "")
        # Host of the same database, if Home Assistant writes into it as well
        self.twin = ""
        # Measurements that get values, but not from this app
        self.foreign: set[str] = set()
        self._foreign_at = 0.0
        self._begun = time.time()
        self._label_lock = asyncio.Lock()
        # Newest point per measurement at start, None until the database answers
        self._anchors: dict[str, tuple[int, Any]] | None = None
        self._anchors_ready = asyncio.Event()
        self._started = False
        self._app_start_gap = True
        self._status_sent = (0.0, "")
        self._facts: tuple[float, dict[str, Any]] = (0.0, {})
        # Written values per day
        self._count_file = data / "written.json"
        self._counts: dict[str, int] = {}
        with contextlib.suppress(OSError, ValueError):
            self._counts = json.loads(self._count_file.read_text("utf-8"))
        self._counted = 0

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
            self._watch_loop,
            self.care.loop,
        ):
            self.spawn(self._guard(job))

    async def stop(self) -> None:
        """Save everything, called when HA stops the app."""
        self._stopped_file.write_text(str(time.time_ns()), "utf-8")
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.overview.close()
        if self.buffer.in_memory and self.writer.connected:
            try:
                await asyncio.wait_for(self.writer.flush(), 5)
            except TimeoutError:
                _LOGGER.warning("InfluxDB did not answer in time while stopping")
        if self.buffer.in_memory:
            count = self.buffer.in_memory
            self.buffer.spill()
            _LOGGER.info("%s waiting values saved to disk", count)
        self._save_counts()

    def _count(self) -> None:
        """Add what was written since the last call to the present day."""
        if new := self.writer.written - self._counted:
            self._counted += new
            today = time.strftime("%Y-%m-%d")
            self._counts[today] = self._counts.get(today, 0) + new

    def _save_counts(self) -> None:
        self._count()
        for day in sorted(self._counts)[:-COUNT_DAYS]:
            del self._counts[day]
        self._count_file.write_text(json.dumps(self._counts), "utf-8")
        self.stats.save()

    def spawn(self, coroutine: Any) -> asyncio.Task[Any]:
        """Run in the background until the app stops."""
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @contextlib.contextmanager
    def _shown(self, text: str) -> Iterator[None]:
        """Mention some work in the list of jobs."""
        key = time.monotonic_ns()
        self._background[key] = text
        try:
            yield
        finally:
            del self._background[key]

    def background(self) -> list[str]:
        """What is going on apart from the jobs."""
        found = list(self._background.values())
        if self.sizes.running:
            found.append(
                f"Werte je Messreihe zählen, {self.sizes.done} von {self.sizes.total}"
            )
        return found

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

    def _record(self, logger: EntityLogger, points: list[Point]) -> None:
        if logger.guard.dropped:
            self._hold_back(logger)
        # Without a database there is nothing to wait for
        if points and self.settings.connection.complete:
            self.buffer.add([to_line(point) for point in points])
            self.stats.count(logger.entity_id, len(points))

    def _hold_back(self, logger: EntityLogger) -> None:
        """List values that were not written."""
        found, logger.guard.dropped = logger.guard.dropped, []
        attributes = self.states.get(logger.entity_id, {}).get("attributes", {})
        name = str(attributes.get("friendly_name") or logger.entity_id)
        if self.held.add(
            logger.entity_id, name, attributes.get("unit_of_measurement"), found
        ):
            _LOGGER.info(
                "%s: implausible value held back: %s",
                logger.entity_id,
                ", ".join(x.state for x in found),
            )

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
            self._count()
            if self.ha.connected:
                now = time.time_ns()
                for logger in self.loggers.values():
                    self._record(logger, logger.on_tick(now))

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
                self._record(logger, logger.on_sample(sample))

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
                    self._record(logger, logger.on_sample(self._sample(state, True)))
            case "automation_triggered" | "script_started":
                self._triggers[event["context"]["id"]] = data["entity_id"]
                while len(self._triggers) > 1000:
                    self._triggers.popitem(last=False)
            case kind if kind.endswith("_registry_updated"):
                if self._registry_task is None or self._registry_task.done():
                    self._registry_task = self.spawn(self._reload_registry())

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
                self._record(logger, logger.on_sample(self._sample(state)))
        self._started = True
        try:
            await self._load_registry()
        except HomeAssistantError as err:
            _LOGGER.warning("Labels could not be read, the last state stays: %s", err)
        present = {
            key: to_ns(states[key]["last_updated"]) for key in before if key in states
        }
        self.spawn(self._fill_gap(before, present, time.time_ns(), first))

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
                    self._record(logger, logger.on_sample(self._sample(state)))
            changed = True
        return changed

    def _set_on(self, entity_id: str, on: bool, recent: bool = True) -> None:
        record = self.settings.entity(entity_id)
        record["on"] = on
        if entry := self._registry.get(entity_id):
            record["reg_id"] = entry["id"]
        if not on:
            self.loggers.pop(entity_id, None)
            record["off"] = time.time()
            # Soon look who goes on writing
            self._foreign_at = 0.0
            return
        record.pop("off", None)
        self.foreign.discard(self.settings.measurement(entity_id))
        # Home Assistant now has an entity with the name of a copy
        record.pop("copy", None)
        record.pop("like", None)
        record["since"] = time.time() if recent else 0
        logger = self.loggers[entity_id] = self._new_logger(entity_id)
        if state := self.states.get(entity_id):
            self._record(logger, logger.start(self._sample(state), time.time_ns()))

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
        self._anchors = await self.influx.last_points(measurements, since)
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
                key: min(until, self._anchors.get(logger.measurement, (0, None))[0])
                for key, logger in before.items()
            }
        else:
            anchors = {key: logger.seen_ts for key, logger in before.items()}
        # Entities without any point have no gap, only their present state counts
        known = [ts for ts in anchors.values() if ts]
        if not known:
            if first:
                for entity_id in before:
                    self._write_present(entity_id, 0, set())
            return
        with self._shown("Lücke aus dem HA-Verlauf schließen"):
            await asyncio.sleep(max(0, GAP_DELAY - (time.time_ns() - until) / SECOND))
            await self._close_gap(before, present, until, first, anchors)

    async def _close_gap(
        self,
        before: dict[str, EntityLogger],
        present: dict[str, int],
        until: int,
        first: bool,
        anchors: dict[str, int],
    ) -> None:
        known = [ts for ts in anchors.values() if ts]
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
                # A wrong value right after a restart is compared with the old one
                stored = self._anchors.get(logger.measurement, (0, None))[1]
                logger.guard.accept(str(stored))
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
            present_state = self.states.get(entity_id, {}).get("state")
            points += logger.settle(present_state)
            refused = {x.ts for x in logger.guard.dropped}
            points = [p for p in points if p.ts > anchor and p.ts not in edited]
            self._record(logger, points)
            count += len(points)
            if first:
                newest = max((p.ts for p in points), default=anchor)
                self._write_present(entity_id, newest, edited | refused)
        if count:
            _LOGGER.info("%s values filled in from the HA history", count)

    async def adopt_history(self, entity_id: str, write: bool) -> dict[str, Any]:
        """Take over what HA recorded before the entity was switched on.

        Only the time between the switching on and the last point before it is
        filled, so nothing that exists is touched.
        """
        self.require_known(entity_id)
        if not write:
            return await self._adopt(entity_id, write)
        with self._shown(f"HA-Verlauf von {self.name(entity_id)} übernehmen"):
            return await self._adopt(entity_id, write)

    async def _adopt(self, entity_id: str, write: bool) -> dict[str, Any]:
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
        rows = await self.recorded(entity_id, before, first)
        # Without writing, new texts must not get a number yet
        numbers = self.settings.numbers(entity_id)
        if not write:
            numbers = StateNumbers(deepcopy(record))
        logger = EntityLogger(entity_id, name, self.settings.rules(entity_id), numbers)
        present = self.states.get(entity_id, {}).get("state")
        samples = [Sample(ts, row["s"], row.get("a", {})) for ts, row in rows]
        found = [point for sample in samples for point in logger.on_sample(sample)]
        found += logger.settle(present)
        edited = self.journal.touched(name, before)
        points = [
            point
            for point in found
            if before + JITTER_NS < point.ts < first - JITTER_NS
            and point.ts not in edited
        ]
        if write:
            if logger.guard.dropped:
                self._hold_back(logger)
            for i in range(0, len(points), 5000):
                await self.writer.send([to_line(p) for p in points[i : i + 5000]])
        if not points:
            return nothing
        return {
            "count": len(points),
            "start": str(points[0].ts),
            "end": str(points[-1].ts),
        }

    async def recorded(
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
                logger,
                [
                    Point(
                        logger.measurement, reading.tags, dict(reading.fields), reading.ts
                    )
                ],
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
            self._save_counts()
            self._status_sent = (time.time(), present)

    async def _watch_loop(self) -> None:
        """Look for silent entities and tell Home Assistant about problems."""
        checked = 0.0
        while True:
            await asyncio.sleep(5)
            if self.writer.connected and time.time() - self._size_at > SIZE_SECONDS:
                self._size_at = time.time()
                with contextlib.suppress(InfluxError):
                    if (size := await self.influx.disk_size()) is not None:
                        self.stats.size(size)
            if not self.ha.connected:
                continue
            try:
                if time.time() - checked > WATCH_SECONDS:
                    checked = time.time()
                    await self._find_silent()
                    with contextlib.suppress(HomeAssistantError):
                        await self._find_twin()
                    if (
                        self.writer.connected
                        and time.time() - self._foreign_at > FOREIGN_SECONDS
                    ):
                        with contextlib.suppress(InfluxError):
                            await self.find_foreign()
                await self._send_problem()
            except HomeAssistantError as err:
                _LOGGER.warning("Monitoring not possible: %s", err)

    async def _find_twin(self) -> None:
        """Does the InfluxDB integration of Home Assistant write into our database?"""
        entries = await self.ha.command("config_entries/get", domain="influxdb")
        self.twin = ""
        for entry in entries:
            # The title is "database (host)", nothing else tells where it writes to
            database, _, host = entry["title"].rpartition(" (")
            if (
                entry["state"] == "loaded"
                and database == self.settings.connection.database
            ):
                self.twin = host.rstrip(")")

    async def find_foreign(self) -> dict[str, int]:
        """Who gets values from somebody else? Returns the newest time of all."""
        newest = await self.influx.newest()
        own = {x.measurement for x in self.loggers.values()}
        limit = time.time() - RECENT_SECONDS
        since: dict[str, float] = {}
        for entity_id, record in self.settings.entities.items():
            if record.get("on"):
                continue
            # The last values may be our own
            before = record.get("off", self._begun if "since" in record else 0)
            name = self.settings.measurement(entity_id)
            since[name] = max(since.get(name, 0), before + OWN_SECONDS)
        copies = self.care.copies.visible()
        self.foreign = {
            name
            for name, ts in newest.items()
            if name not in own
            and name not in copies
            and ts / SECOND > max(limit, since.get(name, 0))
        }
        self._foreign_at = time.time()
        return newest

    def foreign_writer(self, entity_id: str) -> str:
        """Who else writes an entity that is switched off here."""
        if (
            self.settings.entities.get(entity_id, {}).get("on")
            or self.settings.measurement(entity_id) not in self.foreign
        ):
            return ""
        return "ha" if self.twin else "other"

    async def _find_silent(self) -> None:
        limits = {
            key: x.rules.silent_h * 3600
            for key, x in self.loggers.items()
            if x.rules.silent_h and key in self.states
        }
        reports = await self.ha.last_reported(list(limits)) if limits else {}
        now = time.time()
        self._silent = {
            key: now - max(times) / SECOND
            for key, times in reports.items()
            if now - max(times) / SECOND > limits[key]
        }

    async def _send_problem(self) -> None:
        problems = [m["text"] for m in self.messages() if m["problem"]]
        sent, before = self._problem_sent
        content = json.dumps(problems, ensure_ascii=False)
        if content == before and time.time() - sent < STATUS_INTERVAL:
            return
        await self.ha.set_state(
            PROBLEM_SENSOR,
            "on" if problems else "off",
            {
                "friendly_name": "Influx Logger Problem",
                "device_class": "problem",
                "messages": problems,
                "silent_entities": sorted(self._silent),
                "held_values": len(self.held.items),
            },
        )
        self._problem_sent = (time.time(), content)

    def name(self, entity_id: str) -> str:
        """Readable name, a copy has the one of its original."""
        attributes = self.state_of(entity_id).get("attributes", {})
        name = str(attributes.get("friendly_name") or self.origin(entity_id))
        return f"{name}, Kopie" if self.is_copy(entity_id) else name

    def messages(self) -> list[dict[str, Any]]:
        """Everything the user should know, problems first."""
        found: list[dict[str, Any]] = []

        def add(
            kind: str, text: str, detail: str, problem: bool, target: Any = ""
        ) -> None:
            found.append(
                {
                    "kind": kind,
                    "text": text,
                    "detail": detail,
                    "problem": problem,
                    "target": target,
                }
            )

        writer = self.writer
        if not self.settings.connection.complete:
            add("setup", "Noch keine Datenbank eingetragen", "", False)
        elif writer.connected is False:
            down = time.time() - (writer.down_since or time.time())
            waiting = self.buffer.in_memory + self.buffer.on_disk
            add(
                "influx",
                "InfluxDB ist nicht erreichbar",
                f"{writer.error}. {waiting} Werte warten.",
                down > DOWN_SECONDS,
            )
        if not self.ha.connected:
            add("ha", "Home Assistant ist nicht verbunden", self.ha.error, True)
        if self._label_lost:
            add(
                "label",
                f"Das Label „{self.settings.label}“ fehlt in Home Assistant",
                "Ohne Label wird nichts aufgezeichnet.",
                True,
            )
        if self.buffer.dropped:
            add(
                "dropped",
                f"{self.buffer.dropped} Werte sind verloren gegangen",
                "Der Puffer war voll.",
                True,
            )
        for name, (_, text) in writer.rejections.items():
            target = next(
                (key for key, x in self.loggers.items() if x.measurement == name), ""
            )
            add("refused", f"InfluxDB lehnt Werte ab: {name or '?'}", text, True, target)
        for entry in self.journal.everything():
            if entry["state"] == INTERRUPTED and not self.care.running:
                add(
                    "interrupted",
                    f"Ein Auftrag wurde unterbrochen: {entry['measurement']}",
                    "Rückgängig machen stellt den alten Stand wieder her.",
                    True,
                    entry["id"],
                )
        for entity_id, seconds in sorted(self._silent.items()):
            add(
                "silent",
                f"{self.name(entity_id)} meldet sich nicht",
                f"Seit {seconds / 3600:.0f} Stunden kam kein Wert.",
                True,
                entity_id,
            )
        if self.twin:
            count = sum(1 for x in self.states if self.foreign_writer(x))
            add(
                "twin",
                "Home Assistant schreibt auch selbst in"
                f" „{self.settings.connection.database}“",
                f"Die InfluxDB-Integration ist noch aktiv (Server {self.twin}). Zum"
                " Umstieg ist das in Ordnung, Werte stehen nicht doppelt da. Was die App"
                " weglässt, rundet oder zurückhält, schreibt Home Assistant aber"
                " trotzdem."
                + (
                    f" {count} Entitäten sind in der App ausgeschaltet und bekommen von"
                    " dort weiter Werte."
                    if count > 1
                    else " Eine Entität ist in der App ausgeschaltet und bekommt von dort"
                    " weiter Werte."
                    if count
                    else ""
                )
                + " Danach die Integration dort ausschalten.",
                False,
            )
        if self.held.items:
            count = len(self.held.items)
            add(
                "held",
                "1 Wert zurückgehalten"
                if count == 1
                else f"{count} Werte zurückgehalten",
                "Unmögliche Sprünge, bitte entscheiden.",
                False,
            )
        limit = time.time_ns() - UNAVAILABLE_HOURS * 3600 * SECOND
        gone = [
            key
            for key in self.loggers
            if self.ha.connected
            and (
                key not in self.states
                or (
                    self.states[key]["state"] == "unavailable"
                    and to_ns(self.states[key]["last_changed"]) < limit
                )
            )
        ]
        for entity_id in sorted(gone)[:10]:
            add(
                "unavailable",
                f"{self.name(entity_id)} ist nicht verfügbar",
                "Gibt es in Home Assistant nicht mehr."
                if entity_id not in self.states
                else "Seit mehr als einem Tag.",
                False,
                entity_id,
            )
        return found

    async def decide(self, ids: list[str], write: bool) -> dict[str, Any]:
        """Write values that were held back after all, or forget them."""
        items = self.held.take(ids)
        points = []
        for item in items if write else []:
            entity_id = item["entity"]
            state = self.states.get(entity_id, {})
            logger = self._new_logger(entity_id)
            fields = logger.preview(
                Sample(int(item["time"]), item["state"], state.get("attributes", {}))
            )
            tags = build_tags(entity_id, logger.measurement, state.get("attributes", {}))
            if fields:
                points.append(Point(logger.measurement, tags, fields, int(item["time"])))
        await self._write_points(points)
        self._settle()
        self.held.remove([item["id"] for item in items])
        return {"count": len(items)}

    async def sparks(self) -> dict[str, list[Any]]:
        """Small curves of the last 24 hours for the list."""
        at, found = self._sparks
        if time.time() - at > SPARK_SECONDS and self.writer.connected:
            names = {x.measurement: key for key, x in self.loggers.items()}
            since = time.time_ns() - 86_400 * SECOND
            recent = await self.influx.recent(list(names), since, SPARK_SLOT)
            found = {
                names[name]: [[ts // 1_000_000, float(f"{value:.5g}")] for ts, value in x]
                for name, x in recent.items()
            }
            self._sparks = (time.time(), found)
        return found

    def values_changed(self) -> None:
        """A job is over, nothing that was read before is valid any more."""
        self._sparks = (0.0, {})
        self._facts = (0.0, {})
        self._settle()

    def _settle(self) -> None:
        """Hourly values may be remembered again, unless something is still going on."""
        if not self.edit_lock.locked():
            self.overview.settle()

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
            "twin": bool(self.twin),
            "written": self._written(),
            "messages": self.messages(),
            "held": len(self.held.items),
            "job": self.care.status(),
            # Working and waiting jobs
            "active": len(self.care.queue.requests()),
            "label_lost": self.settings.label if self._label_lost else None,
            "rejections": [
                {"measurement": name, "at": at, "text": reason}
                for name, (at, reason) in sorted(
                    writer.rejections.items(), key=lambda x: -x[1][0]
                )
            ],
        }

    def _written(self) -> dict[str, Any]:
        """Written values today and on average over the last full days."""
        self._count()
        today = time.strftime("%Y-%m-%d")
        # The first day is only a part of a day
        full = sorted(day for day in self._counts if day != today)[1:][-7:]
        average = sum(self._counts[day] for day in full) / len(full) if full else None
        return {"today": self._counts.get(today, 0), "average": average}

    def activity(self) -> dict[str, Any]:
        """What was written in the last hours and by whom."""
        yesterday, writers = self.stats.writers()
        return {
            "hours": self.stats.hours(),
            "yesterday": yesterday,
            "writers": [
                {"id": key, "name": self.name(key), "count": count}
                for key, count in writers[:10]
            ],
            **self.stats.sizes(),
        }

    async def database(self) -> dict[str, Any]:
        """Facts about the database for the status page."""
        at, facts = self._facts
        if time.time() - at > FACTS_SECONDS or (
            facts.get("database") != self.settings.connection.database
        ):
            facts = await self.influx.facts()
            facts["username"] = self.settings.connection.username
            for key in ("first", "last"):
                facts[key] = facts[key] // 1_000_000 if facts[key] else None
            self._facts = (time.time(), facts)
        return facts

    async def largest(self, recount: bool = False) -> dict[str, Any]:
        """Measurements by size. Counts them in the background if necessary."""
        sizes = self.sizes
        if (
            self.writer.connected
            and not sizes.running
            and not self.care.running
            and (recount or sizes.outdated(self.influx))
        ):
            self.spawn(sizes.count(self.influx, everything=recount))
            await asyncio.sleep(0)
        size = await self.influx.disk_size()
        writers = {x.measurement: key for key, x in self.loggers.items()}
        copies = self.care.copies.visible()
        return {
            "at": sizes.at,
            "running": sizes.running,
            "done": sizes.done,
            "total": sizes.total,
            "error": sizes.error,
            "items": [
                item
                | {
                    "entity": (key := writers.get(item["name"])),
                    "title": self.name(key or item["name"]),
                    "number": self.care.is_number(key or item["name"]),
                    "copy": item["name"] in copies,
                    "keep": item["name"] in self.settings.keep,
                }
                for item in sizes.list(self.influx, size)
            ],
        }

    # --- requests of the UI -----------------------------------------------

    def _copy(self, entity_id: str) -> dict[str, Any] | None:
        record = self.settings.entities.get(entity_id, {})
        return record if record.get("copy") else None

    def is_copy(self, entity_id: str) -> bool:
        """Is it a copied measurement and no entity?"""
        return self._copy(entity_id) is not None

    def origin(self, entity_id: str) -> str:
        """The entity itself, or the one a copy was made of."""
        record = self._copy(entity_id)
        return record["copy"]["of"] if record else entity_id

    def state_of(self, entity_id: str) -> dict[str, Any]:
        """Present state, for a copy the one of its original when it was made."""
        if record := self._copy(entity_id):
            return record.get("like", {})
        return self.states.get(entity_id, {})

    def registered(self, entity_id: str) -> bool:
        """Does Home Assistant know this entity, also without a state?"""
        return entity_id in self._registry

    def require_known(self, entity_id: str) -> None:
        """Refuse an id that never existed."""
        if (
            entity_id not in self.states
            and entity_id not in self._registry
            and entity_id not in self.settings.entities
        ):
            raise NotPossible("Diese Entität gibt es in Home Assistant nicht.")

    def _attributes(self, entity_id: str) -> list[dict[str, Any]]:
        """All attributes of an entity, common ones are marked."""
        if self.is_copy(entity_id):
            return []
        attributes = self.states.get(entity_id, {}).get("attributes", {})
        chosen = self.settings.rules(entity_id).attributes
        platform = self._registry.get(entity_id, {}).get("platform")
        technical = DOMAIN_ATTRIBUTES.get(
            entity_id.partition(".")[0], set()
        ) | PLATFORM_ATTRIBUTES.get(platform, set())
        names = {k for k in attributes if k not in ("friendly_name", "device_name")}
        if chosen != "all":
            names |= set(chosen)
        return [
            {
                "name": name,
                "value": _readable(attributes.get(name)),
                "on": chosen == "all" or name in chosen,
                "common": name in COMMON_ATTRIBUTES
                or name in technical
                or isinstance(attributes.get(name), (list, dict)),
            }
            for name in sorted(names)
        ]

    def set_attribute(self, entity_id: str, name: str, on: bool) -> None:
        """Record an attribute or not, the other options stay."""
        self.require_known(entity_id)
        self._refuse_copy(entity_id)
        chosen = [a["name"] for a in self._attributes(entity_id) if a["on"]]
        chosen = [x for x in chosen if x != name] + ([name] if on else [])
        self.settings.entity(entity_id).setdefault("rules", {})["attributes"] = chosen
        self._reconfigure(entity_id)
        self.settings.save()

    def entities(self, opened: set[str] | None = None) -> list[dict[str, Any]]:
        """All entities. The attributes only of the opened ones, None: of all."""
        result = []
        known = set(self.states) | {
            key for key, record in self.settings.entities.items() if record.get("on")
        }
        limit = time.time() - RECENT_SECONDS
        for entity_id in known:
            if self.is_copy(entity_id):
                # Home Assistant got an entity of this name later
                continue
            state = self.states.get(entity_id, {})
            attributes = state.get("attributes", {})
            record = self.settings.entities.get(entity_id, {})
            extra = [
                a
                for a in self._attributes(entity_id)
                if a["on"] or (a["value"] is not None and not a["common"])
            ]
            result.append(
                {
                    "extra": len(extra),
                    "attributes": extra if opened is None or entity_id in opened else [],
                    "id": entity_id,
                    "name": str(attributes.get("friendly_name") or entity_id),
                    "state": state.get("state", "unavailable"),
                    "unit": attributes.get("unit_of_measurement"),
                    "device_class": attributes.get("device_class"),
                    "on": bool(record.get("on")),
                    "renamed": bool(record.get("renamed_from")),
                    "writer": self.foreign_writer(entity_id),
                    # Attributes are chosen for nearly every entity, that says nothing
                    "own": sorted(record.get("rules", {}).keys() - {"attributes"}),
                    **self._place(entity_id),
                    "recent": record.get("since", 0)
                    if record.get("on") and record.get("since", 0) > limit
                    else 0,
                }
            )
        result += [self._copy_row(key) for key in self.care.copies.visible()]
        result.sort(key=lambda e: (e["name"].casefold(), e["id"]))
        return result

    def _copy_row(self, name: str) -> dict[str, Any]:
        """A copy in the list of entities."""
        state = self.state_of(name)
        attributes = state.get("attributes", {})
        return {
            "extra": 0,
            "attributes": [],
            "id": name,
            "name": self.name(name),
            # The number only tells what kind of values there are
            "state": state.get("state", ""),
            "unit": attributes.get("unit_of_measurement"),
            "device_class": attributes.get("device_class"),
            "on": False,
            "renamed": False,
            "writer": "",
            "own": [],
            **self._place(name),
            "recent": 0,
            "copy": self.settings.entities[name]["copy"],
        }

    def entity(self, entity_id: str) -> dict[str, Any]:
        """Details of one entity."""
        self.require_known(entity_id)
        record = self.settings.entities.get(entity_id, {})
        state = self.state_of(entity_id) or None
        attributes = state.get("attributes", {}) if state else {}
        logger = self.loggers.get(entity_id)
        # On a copy, looking at an entity must not assign any numbers
        copy = deepcopy(record)
        preview = EntityLogger(
            entity_id,
            self.settings.measurement(entity_id),
            self.settings.rules(entity_id),
            StateNumbers(copy),
        )
        written = {}
        if state and not record.get("copy"):
            written = preview.preview(self._sample(state))
        numbers = StateNumbers(copy).everything
        domain = self.origin(entity_id).partition(".")[0]
        kind = (
            entity_kind(state["state"], domain, attributes)
            if state and state["state"] not in NO_VALUE_STATES
            else None
        )
        return {
            "id": entity_id,
            "name": self.name(entity_id),
            "copy": record.get("copy"),
            **self._place(entity_id),
            "state": state["state"] if state else "unavailable",
            "unit": attributes.get("unit_of_measurement"),
            "device_class": attributes.get("device_class"),
            "kind": kind,
            "written": written,
            "numbers": numbers,
            # Not for a plain switch, its two states always are 1 and 0
            # As Unix time a date needs no table of numbers
            "date": unix_time(str(state["state"])) is not None if state else False,
            "mappable": kind == "text"
            or (kind != "number" and domain not in TWO_STATE_DOMAINS and bool(numbers)),
            "on": bool(record.get("on")),
            "writer": self.foreign_writer(entity_id),
            "has_label": entity_id in self._registry,
            "measurement": self.settings.measurement(entity_id),
            "renamed_from": record.get("renamed_from"),
            "rules": record.get("rules", {}),
            "defaults": self.settings.defaults,
            "attributes": self._attributes(entity_id),
            "rejected": logger.rejected if logger else 0,
            "state_class": attributes.get("state_class"),
            "counter": is_counter(attributes, self.settings.rules(entity_id)),
            "condense": record.get("condense"),
            "count": self.stats.counted(entity_id),
            "reported": state.get("last_reported") if state else None,
            "last_change": str(logger.last_change_ts)
            if logger and logger.last_change_ts
            else None,
        }

    def _refuse_copy(self, entity_id: str) -> None:
        if self.is_copy(entity_id):
            raise NotPossible("Eine Kopie wird nicht aufgezeichnet.")

    async def set_enabled(self, entity_id: str, on: bool) -> None:
        """Switch in the app: sets or removes the label in HA."""
        self.require_known(entity_id)
        self._refuse_copy(entity_id)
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
        self.require_known(entity_id)
        self._refuse_copy(entity_id)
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
        if name != entity_id and self.is_copy(name):
            raise InvalidSettings("Unter diesem Namen liegt eine Kopie.")
        record = self.settings.entity(entity_id)
        record["rules"] = rules
        if numbers is not None:
            # Without a number and never had one: still open, not a decision
            seen, old = record.get("seen", []), record.get("numbers", {})
            record["numbers"] = {
                text: number
                for text, number in numbers.items()
                if number is not None or text in old or text not in seen
            }
        if name == entity_id:
            record.pop("measurement", None)
            record.pop("renamed_from", None)
        else:
            record["measurement"] = name
        self._reconfigure(entity_id)
        self.settings.save()

    def set_numbers(self, entity_id: str, numbers: dict[str, float | None]) -> None:
        """Assign numbers to some texts, all others stay as they are."""
        record = self.settings.entity(entity_id)
        old = record.get("numbers", {})
        # Without a number and never had one: still open, not a decision
        record["numbers"] = old | {
            text: number
            for text, number in numbers.items()
            if number is not None or text in old
        }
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
                self._record(logger, logger.adopt(self._sample(state), time.time_ns()))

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

    def source_client(self, data: dict[str, Any]) -> InfluxV1:
        """Access to a database that values are taken from."""
        own = self.settings.connection
        if str(data.get("url") or "").strip():
            connection = self._connection(data)
        else:
            connection = replace(own, database=str(data.get("database") or "").strip())
        if not connection.url:
            raise InvalidSettings("Bitte die Adresse der Datenbank eingeben.")
        same = (own.url, own.database) == (connection.url, connection.database)
        return InfluxV1(self._session, connection, self.overview if same else None)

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
        old = self.settings.connection
        if (old.url, old.database) != (connection.url, connection.database):
            self.stats.forget_sizes()
            self._size_at = 0.0
            self.values_changed()
        started = connection.complete and not self.settings.connection.complete
        self.settings.connection = connection
        self.influx.connection = connection
        self.settings.save()
        self.writer.connected = None
        self.writer.forget_rejections()
        if started:
            for entity_id, logger in self.loggers.items():
                if state := self.states.get(entity_id):
                    self._record(
                        logger, logger.start(self._sample(state), time.time_ns())
                    )
        self.writer.retry_now()

    # --- values -----------------------------------------------------------

    async def values(
        self,
        entity_id: str,
        start: int,
        end: int,
        field: str = "",
        mark: tuple[int, int] | None = None,
        limit: int = LIST_LIMIT,
        everything: bool = False,
    ) -> dict[str, Any]:
        """Chart, first and last value and the newest points of a range.

        field is an attribute, empty for the value itself. mark is a part of the
        range, the list then only contains its points.
        """
        self.require_known(entity_id)
        name = self.settings.measurement(entity_id)
        types = await self.influx.fields(name)
        attributes = sorted(
            {
                key.removesuffix("_str") if kind == "string" else key
                for key, kind in types.items()
                if key not in INTERNAL_FIELDS
            }
        )
        if field and field not in attributes:
            field = ""
        names = _field_names(field, types)
        if everything:
            extent = await self.influx.extent(name, names) if names else None
            start, end = extent or (start, end)
        summary = await self.influx.summary(name, names, start, end)
        chart = summary.pop("chart")
        for key in ("first", "last"):
            if summary[key]:
                summary[key]["t"] = str(summary[key]["t"])
        for key in ("min_at", "max_at"):
            if summary[key]:
                summary[key] = str(summary[key])
        listed = summary["count"]
        first, last = mark or (start, end)
        if mark and listed:
            listed = (await self.influx.summary(name, names, first, last))["count"]
        points = await self._newest(name, names, first, last, limit) if listed else []
        return {
            "measurement": name,
            "from": start // 1_000_000,
            "to": end // 1_000_000,
            "field": field,
            "fields": attributes,
            "summary": summary,
            "listed": listed,
            # Milliseconds are enough for drawing
            "chart": [[ts // 1_000_000, value] for ts, value in chart],
            "points": [
                self._describe(point, field, later.ts if later else None)
                for point, later in zip(points, [None, *points], strict=False)
            ],
            "journal": self.journal.list(name),
        }

    async def _newest(
        self, name: str, names: list[str], start: int, end: int, limit: int
    ) -> list[Point]:
        """Newest points that contain one of the fields."""
        limit = max(1, min(limit, MOST_LISTED))
        found: list[Point] = []
        while len(found) < limit:
            times = await self.influx.field_times(
                name, names, start, end, limit - len(found)
            )
            if not times:
                break
            # Other points can be in between, they only have other fields
            points = await self.influx.points(
                name, times[-1], times[0], 5 * MOST_LISTED, newest_first=True
            )
            found += [p for p in points if any(key in p.fields for key in names)]
            end = points[-1].ts - 1
        return found[:limit]

    @staticmethod
    def _describe(
        point: Point, field: str = "", following: int | None = None
    ) -> dict[str, Any]:
        fields = point.fields
        if fields.get(FIELD_CORRECTED):
            kind = "korrigiert"
        elif fields.get(FIELD_CHANGED_BY):
            kind = f"durch {fields[FIELD_CHANGED_BY]}"
        elif fields.get(FIELD_REPEATED):
            # The step belongs to the change one millisecond later
            step = following is not None and following - point.ts == MILLISECOND
            kind = "Stufe" if step else "wiederholt"
        elif point.tags.get("source"):
            kind = f"aus {point.tags['source']}"
        else:
            kind = ""
        value = fields.get(FIELD_VALUE)
        main = {
            "value": int(fields[FIELD_BOOL]) if FIELD_BOOL in fields else value,
            "state": fields.get(FIELD_STATE),
        }
        return {
            "time": str(point.ts),
            "tags": point.tags,
            **main,
            # What the chart shows, the value itself or an attribute
            "shown": fields.get(field, fields.get(f"{field}_str"))
            if field
            else main["value"]
            if main["state"] is None
            else main["state"],
            "kind": kind,
            "extra": {k: v for k, v in fields.items() if k not in INTERNAL_FIELDS},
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

    @contextlib.asynccontextmanager
    async def _editing(self) -> AsyncIterator[None]:
        """Alone in the database. A long job is named instead of waiting for it."""
        if self.care.running:
            raise NotPossible(
                f"Gerade läuft „{self.care.job.title}“, bitte das Ende abwarten."
            )
        try:
            async with self.edit_lock:
                yield
        finally:
            self._settle()

    async def delete_points(
        self, entity_id: str, targets: list[tuple[int, dict[str, str]]], field: str = ""
    ) -> dict[str, Any]:
        """Delete single points or one attribute of them, a copy is kept for undo."""
        async with self._editing():
            return {"count": (await self.remove_points(entity_id, targets, field)).count}

    async def remove_points(
        self, entity_id: str, targets: list[tuple[int, dict[str, str]]], field: str
    ) -> Entry:
        """Like delete_points, for a job that is already alone."""
        self.require_known(entity_id)
        name = self.settings.measurement(entity_id)
        points = await self._find(name, targets)
        if not points:
            raise NotPossible("Diese Werte gibt es nicht mehr.")
        copy = self.journal.begin(name, "delete")
        copy.add(points)
        entry = copy.commit()
        await self.influx.delete_points(name, [(p.ts, p.tags) for p in points])
        await self._write_rest(points, field)
        return entry

    async def delete_range(
        self, entity_id: str, start: int, end: int, field: str = ""
    ) -> dict[str, Any]:
        """Delete a range or one attribute in it, a copy is kept for undo."""
        async with self._editing():
            return {
                "count": (await self.remove_range(entity_id, start, end, field)).count
            }

    async def remove_range(
        self, entity_id: str, start: int, end: int, field: str
    ) -> Entry:
        """Like delete_range, for a job that is already alone."""
        self.require_known(entity_id)
        name = self.settings.measurement(entity_id)
        copy = self.journal.begin(name, "delete")
        kept: list[Point] = []
        count = last = 0
        try:
            async for points in self.influx.iter_points(name, start, end):
                copy.add(points)
                last = points[-1].ts
                if field:
                    kept += points
                    count += sum(
                        field in p.fields or f"{field}_str" in p.fields for p in points
                    )
                else:
                    count += len(points)
        except BaseException:
            copy.abort()
            raise
        if not count:
            copy.abort()
            raise NotPossible("In diesem Zeitraum gibt es keine Werte.")
        entry = copy.commit(count)
        # Not beyond the last saved point, new ones may have arrived meanwhile
        await self.influx.delete_range(name, start, last)
        await self._write_rest(kept, field)
        return entry

    async def _write_rest(self, points: list[Point], field: str) -> None:
        """InfluxDB can't delete a single field, so the other ones are written again."""
        if not field:
            return
        gone = {field, f"{field}_str"}
        rest = []
        for point in points:
            fields = {k: v for k, v in point.fields.items() if k not in gone}
            if set(fields) - INTERNAL_FIELDS or set(fields) & set(MAIN_FIELDS):
                rest.append(replace(point, fields=fields))
        await self._write_points(rest)

    async def _write_points(self, points: list[Point]) -> None:
        self.influx.touch_points(points)
        for i in range(0, len(points), WRITE_BATCH):
            await self.influx.write([to_line(p) for p in points[i : i + WRITE_BATCH]])

    async def correct(
        self, entity_id: str, ts: int, tags: dict[str, str], values: dict[str, str]
    ) -> None:
        """Overwrite values of one point, time and tags stay.

        values contains the new texts by field, the empty name is the value itself.
        """
        self.require_known(entity_id)
        name = self.settings.measurement(entity_id)
        async with self._editing():
            points = await self._find(name, [(ts, tags)])
            if not points:
                raise NotPossible("Diesen Wert gibt es nicht mehr.")
            point = points[0]
            fields: dict[str, Any] = {}
            for field, text in values.items():
                if not field:
                    known = self.settings.entities.get(entity_id, {}).get("numbers", {})
                    fields |= corrected_fields(point.fields, text, known)
                elif field in point.fields and field not in INTERNAL_FIELDS:
                    fields |= corrected_attribute(point.fields, field, text)
                else:
                    raise NotPossible("Diesen Wert gibt es nicht mehr.")
            if not fields:
                return
            for key in point.int_fields & set(fields):
                if fields[key] != int(fields[key]):
                    raise InvalidSettings("Hier gehen in InfluxDB nur ganze Zahlen.")
            copy = self.journal.begin(name, "correct")
            copy.add([point])
            copy.commit()
            fields[FIELD_CORRECTED] = True
            await self._write_points(
                [Point(name, point.tags, fields, ts, point.int_fields)]
            )

    # --- numbers of texts -------------------------------------------------

    def mapped(self, entity_id: str) -> dict[str, float]:
        """Numbers that stored texts should have."""
        if self.settings.rules(entity_id).store in (STORE_TEXT, STORE_TIME):
            return {}
        numbers = self.settings.entities.get(entity_id, {}).get("numbers", {})
        return {text: n for text, n in numbers.items() if n is not None}

    async def differing(self, name: str, numbers: dict[str, float]) -> int:
        """Stored texts with another number than the present one."""
        types = await self.influx.fields(name)
        if types.get(FIELD_STATE) != "string":
            return 0
        count = 0
        for text, number in numbers.items():
            state = f"{ident(FIELD_STATE)} = {quoted(text)}"
            same = f'{state} AND "{FIELD_VALUE}" = {float(number)!r}'
            count += await self.influx.count_field(name, FIELD_STATE, state)
            count -= await self.influx.count_field(name, FIELD_STATE, same)
        return count

    async def stored_numbers(self, entity_id: str) -> dict[str, Any]:
        """How many stored values have another number than their text has now."""
        self.require_known(entity_id)
        name = self.settings.measurement(entity_id)
        if self.settings.rules(entity_id).store == STORE_TIME:
            return {"count": await self.care.undated(name)}
        return {"count": await self.differing(name, self.mapped(entity_id))}

    async def rewrite_numbers(self, entity_id: str) -> dict[str, Any]:
        """Give stored texts their present number, a copy is kept for undo."""
        self.require_known(entity_id)
        async with self._editing():
            return {"count": await self.care.remap(entity_id)}

    def _proposed(self, entity_id: str) -> dict[str, float | None] | None:
        """Numbers as they would be assigned today, None if nothing changes."""
        old = self.settings.entities.get(entity_id, {}).get("numbers", {})
        attributes = self.states.get(entity_id, {}).get("attributes", {})
        fresh = StateNumbers({})
        for text in old:
            fresh.get(text, entity_id.partition(".")[0], attributes)
        new = old | {
            text: number for text, number in fresh.known.items() if number is not None
        }
        # None is a decision of the user
        new |= {text: None for text, number in old.items() if number is None}
        return new if any(new[text] != number for text, number in old.items()) else None

    def number_proposals(self) -> list[dict[str, Any]]:
        """Entities whose numbers would be different today."""
        return [
            {
                "id": entity_id,
                "name": str(
                    self.states.get(entity_id, {})
                    .get("attributes", {})
                    .get("friendly_name")
                    or entity_id
                ),
                "old": record["numbers"],
                "new": new,
            }
            for entity_id, record in sorted(self.settings.entities.items())
            if record.get("numbers")
            and not record.get("copy")
            and (new := self._proposed(entity_id))
        ]

    async def adopt_proposals(
        self, entity_ids: list[str], stored: bool
    ) -> dict[str, Any]:
        """Take over the proposed numbers, on request for stored values as well."""
        entities = count = 0
        for entity_id in entity_ids:
            if (new := self._proposed(entity_id)) is None:
                continue
            self.settings.entity(entity_id)["numbers"] = new
            self._reconfigure(entity_id)
            self.settings.save()
            entities += 1
            if stored:
                count += (await self.rewrite_numbers(entity_id))["count"]
        return {"entities": entities, "count": count}

    async def _replace_range(
        self, name: str, gone: list[Point], restored: list[Point]
    ) -> None:
        """Replace many points at once, deleting them one by one takes minutes."""

        def key(point: Point) -> tuple[int, tuple[tuple[str, str], ...]]:
            return point.ts, tuple(sorted(point.tags.items()))

        times = [point.ts for point in gone]
        removed = {key(point) for point in gone}
        kept: list[Point] = []
        # If this is interrupted, the copy can be restored like any deletion
        copy = self.journal.begin(name, "delete")
        try:
            async for points in self.influx.iter_points(name, min(times), max(times)):
                copy.add(points)
                kept += [point for point in points if key(point) not in removed]
        except BaseException:
            copy.abort()
            raise
        entry = copy.commit()
        await self.influx.delete_range(name, min(times), max(times))
        await self._write_points(kept + restored)
        self.journal.remove(entry.id)

    async def undo(self, entity_id: str, entry_id: str) -> dict[str, Any]:
        """Restore the points of an intervention."""
        name = self.settings.measurement(entity_id)
        async with self._editing():
            entry = self.journal.get(entry_id)
            if entry is None or entry.measurement != name:
                raise NotPossible("Dieser Eingriff lässt sich nicht mehr zurücknehmen.")
            if self.journal.blocked_by(entry):
                raise NotPossible(
                    "Danach gab es noch einen Eingriff, bitte zuerst den zurücknehmen."
                )
            count = await (
                self.care.restore(entry) if entry.whole else self.restore(entry)
            )
        self.values_changed()
        return {"count": count}

    async def restore(self, entry: Entry) -> int:
        """Put back single points or a deleted range."""
        name = entry.measurement
        if entry.action == "delete":
            count = 0
            for batch in self.journal.batches(entry):
                await self._write_points(batch)
                count += len(batch)
            self.journal.remove(entry.id)
            return entry.count if entry.count < count else count
        points = await asyncio.to_thread(self.journal.points, entry)
        changed = []
        if entry.action == "correct":
            # Removes the mark of the correction as well
            changed = points
        elif entry.action == "numbers":
            # Only a new point can be without number again
            changed = [p for p in points if FIELD_VALUE not in p.fields]
        if len(changed) > SINGLE_DELETES:
            await self._replace_range(name, changed, points)
        else:
            if changed:
                await self.influx.delete_points(name, [(p.ts, p.tags) for p in changed])
            await self._write_points(points)
        self.journal.remove(entry.id)
        return len(points)

    def corrected(
        self, entity_id: str, point: Point, field: str, text: str
    ) -> dict[str, Any] | None:
        """New fields of a point for a job, None if it has no such value."""
        if field:
            key = field if field in point.fields else f"{field}_str"
            if key not in point.fields:
                return None
            return corrected_attribute(point.fields, key, text)
        if set(MAIN_FIELDS).isdisjoint(point.fields):
            return None
        known = self.settings.entities.get(entity_id, {}).get("numbers", {})
        return corrected_fields(point.fields, text, known)

    @staticmethod
    def field_names(field: str, types: dict[str, str]) -> list[str]:
        """Stored fields of the value itself or of an attribute."""
        return _field_names(field, types)


def _readable(value: Any) -> Any:
    """Attribute value for the display."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 300 else text[:300] + "…"


def _field_names(field: str, types: dict[str, str]) -> list[str]:
    """Stored fields of the value itself or of an attribute."""
    if not field:
        return [name for name in MAIN_FIELDS if name in types]
    # "231 V" is stored as number and as text, the number can be drawn
    return [field] if field in types else [f"{field}_str"]


def corrected_attribute(
    fields: dict[str, Any], name: str, text: str
) -> dict[str, float | str]:
    """New value of an attribute, its type stays."""
    text = single_line(text.strip())
    if not text:
        raise InvalidSettings("Bitte einen Wert eingeben.")
    if isinstance(fields[name], str):
        return {name: text}
    try:
        number = float(text.replace(",", "."))
    except ValueError:
        number = float("inf")
    if not abs(number) < float("inf"):
        raise InvalidSettings(f"{name}: Bitte eine Zahl eingeben.")
    return {name: number}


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
