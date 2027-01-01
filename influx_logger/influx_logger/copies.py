"""Copies of measurements, for trying something out without any danger.

A copy has an own name and is never written by the recording. It is stored like an
entity in the settings, with what Home Assistant knew about the original. So all
jobs, the chart and the comparison work with it as well.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
import time
from typing import TYPE_CHECKING, Any

from .errors import NotPossible
from .influx_v1 import InfluxError, InfluxUnreachable, conflict
from .rules import (
    FIELD_BOOL,
    FIELD_STATE,
    FIELD_VALUE,
    NO_VALUE_STATES,
    SECOND,
    STATE_LISTS,
)
from .settings import InvalidSettings

if TYPE_CHECKING:
    from .care import Care
    from .jobs import Job
    from .service import Service

MAIN = (FIELD_VALUE, FIELD_BOOL, FIELD_STATE)
SUFFIX = "_kopie"
# A portion is made larger or smaller, so that it takes some seconds
PORTION = 7 * 86_400 * SECOND
QUICK, SLOW = 2, 8
# Not possible in the address of a page, or only asking for trouble
FORBIDDEN = frozenset('/\\"\n\r\t,')
# What is known about the original and still needed
ATTRIBUTES = {
    "friendly_name", "unit_of_measurement", "state_class", "device_class", "options",
    *STATE_LISTS.values(),
}  # fmt: skip


class Copies:
    """Knows the copies and makes new ones."""

    def __init__(self, service: Service, care: Care) -> None:
        self._service = service
        self._care = care

    def _records(self) -> dict[str, dict[str, Any]]:
        """All copies, also the deleted ones that can be brought back."""
        return {
            name: record
            for name, record in self._service.settings.entities.items()
            if record.get("copy")
        }

    def visible(self) -> dict[str, dict[str, Any]]:
        """Copies in the present database."""
        database = self._service.settings.connection.database
        return {
            name: record
            for name, record in self._records().items()
            if not record["copy"].get("gone")
            and record["copy"].get("database") == database
        }

    def purge(self) -> None:
        """Forget deleted copies that can't be brought back any more."""
        gone = [
            name
            for name, record in self._records().items()
            if record["copy"].get("gone") and not self._service.journal.list(name)
        ]
        for name in gone:
            del self._service.settings.entities[name]
        if gone:
            self._service.settings.save()

    def dropped(self, name: str, backup: bool) -> None:
        """A measurement was deleted."""
        if record := self._records().get(name):
            record["copy"]["gone"] = True
            if not backup:
                del self._service.settings.entities[name]
            self._service.settings.save()

    def restored(self, name: str) -> None:
        """A deleted measurement is back."""
        if record := self._records().get(name):
            record["copy"].pop("gone", None)
            self._service.settings.save()

    # --- names ------------------------------------------------------------

    def _in_use(self, name: str) -> str:
        """Why a name is not possible, apart from the database."""
        service = self._service
        if any(x.measurement == name for x in service.loggers.values()):
            return "Unter diesem Namen wird aufgezeichnet."
        if name in service.states or service.registered(name):
            return "So heißt schon eine Entität in Home Assistant."
        if name in service.settings.entities or service.journal.list(name):
            return "Zu diesem Namen gibt es noch etwas im Protokoll oder in den Regeln."
        return ""

    def _free(self, source: str, stored: set[str]) -> str:
        """Proposal for the name."""
        base = "".join("_" if x in FORBIDDEN else x for x in source)[:180] + SUFFIX
        waiting = {
            x.get("name") for x in self._care.queue.requests() if x.get("kind") == "copy"
        }
        name, number = base, 1
        while name in stored or name in waiting or self._in_use(name):
            number += 1
            name = f"{base}_{number}"
        return name

    def _check(self, name: str, stored: set[str]) -> None:
        if len(name) > 200 or FORBIDDEN & set(name):
            raise InvalidSettings('Dieser Name geht nicht, bitte ohne / \\ " und Komma.')
        if name in stored:
            raise InvalidSettings(
                "Diese Messreihe gibt es schon, bitte einen anderen Namen."
            )
        if why := self._in_use(name):
            raise InvalidSettings(f"{why} Bitte einen anderen Namen.")

    # --- job --------------------------------------------------------------

    async def _plan(self, data: dict[str, Any]) -> dict[str, Any]:
        influx = self._service.influx
        source = str(data.get("measurement") or "")
        stored = set(await influx.measurements())
        if source not in stored:
            raise NotPossible("Diese Messreihe gibt es nicht.")
        name = str(data.get("name") or "").strip()
        if name:
            self._check(name, stored)
        else:
            name = self._free(source, stored)
        start = int(data.get("from") or 0) * 1_000_000
        end = time.time_ns()
        if data.get("to"):
            end = min(end, int(data["to"]) * 1_000_000 + 999_999)
        if start > end:
            raise InvalidSettings("„Von“ liegt nach „Bis“.")
        counts = await influx.counts(source, start, end)
        if not counts:
            raise NotPossible("In diesem Zeitraum gibt es keine Werte.")
        first = await influx.neighbour(source, start, before=False)
        last = await influx.neighbour(source, end + 1, before=True)
        return {
            "source": source, "name": name, "counts": counts,
            "start": start if first is None else first,
            "end": end if last is None else last,
        }  # fmt: skip

    async def preview(self, data: dict[str, Any]) -> dict[str, Any]:
        """Name, number of values and the curve."""
        plan = await self._plan(data)
        influx, source = self._service.influx, plan["source"]
        types = await influx.fields(source)
        names = [x for x in MAIN if x in types]
        chart: list[Any] = []
        if names:
            found = await influx.summary(source, names, plan["start"], plan["end"])
            chart = found["chart"]
        return {
            "name": plan["name"],
            "count": max(plan["counts"].values()),
            "fields": len(plan["counts"]),
            "from": plan["start"] // 1_000_000,
            "to": plan["end"] // 1_000_000,
            "charts": self._care.charts([{"name": "Original", "points": chart}]),
        }

    def _like(self, source: str, types: dict[str, str]) -> dict[str, Any]:
        """Settings of the copy, taken from the entity that writes the original."""
        service = self._service
        entities = service.settings.entities
        owner = next(
            (key for key, x in service.loggers.items() if x.measurement == source),
            next(
                (k for k, x in entities.items() if x.get("measurement") == source), source
            ),
        )
        record, state = entities.get(owner, {}), service.state_of(owner)
        present = state.get("state")
        if present is None or present in NO_VALUE_STATES:
            # Nobody knows it any more, the stored fields tell enough
            present = "text" if FIELD_STATE in types else "0"
            if FIELD_VALUE not in types and FIELD_BOOL in types:
                present = "on"
        attributes = state.get("attributes", {})
        return {
            **{
                key: deepcopy(record[key])
                for key in ("rules", "numbers")
                if key in record
            },
            "like": {
                "state": present,
                "attributes": {k: v for k, v in attributes.items() if k in ATTRIBUTES},
            },
            "copy": {
                "of": record.get("copy", {}).get("of", owner),
                "source": source,
                "database": service.settings.connection.database,
                "at": time.time(),
                "done": False,
            },
        }

    async def run(self, job: Job, data: dict[str, Any]) -> str:
        """Copy inside the database, portion by portion."""
        settings, influx, care = self._service.settings, self._service.influx, self._care
        plan = await self._plan(data)
        source, name, end = plan["source"], plan["name"], plan["end"]
        job.total = max(plan["counts"].values())
        types = await influx.fields(source)
        record = settings.entities[name] = self._like(source, types)
        settings.save()
        try:
            begin, portion = plan["start"], PORTION
            while begin <= end:
                care.check()
                until = min(end, begin + portion)
                clock = time.monotonic()
                count = await care.patiently(
                    influx.copy_range, source, name, begin, until
                )
                clock = time.monotonic() - clock
                job.done = min(job.total, job.done + count)
                if clock > SLOW:
                    portion = max(portion // 2, 3600 * SECOND)
                elif clock < QUICK:
                    portion *= 2
                begin = until + 1
                if not count and begin <= end:
                    # Jump over long times without any value
                    following = await care.patiently(
                        influx.neighbour, source, begin, False
                    )
                    begin = end + 1 if following is None else max(begin, following)
                await asyncio.sleep(0)
            copied = await care.patiently(influx.counts, name, plan["start"], plan["end"])
            if missing := [
                field
                for field, number in plan["counts"].items()
                if copied.get(field, 0) < number
            ]:
                raise NotPossible(
                    f"Die Kopie ist nicht vollständig ({missing[0]}), sie wurde entfernt."
                )
        except asyncio.CancelledError:
            # The app is being stopped, the list shows the incomplete copy
            raise
        except BaseException as err:
            try:
                await care.patiently(influx.drop, name)
            except InfluxUnreachable:
                # Stays visible as incomplete and can be deleted there
                raise err from None
            settings.entities.pop(name, None)
            settings.save()
            if isinstance(err, InfluxError) and conflict(str(err)):
                raise NotPossible(
                    "Unter diesem Namen stand früher etwas anderes, InfluxDB merkt"
                    " sich das. Bitte einen anderen Namen."
                ) from err
            raise
        record["copy"]["done"] = True
        settings.save()
        job.made = name
        return f"{care.amount(job.total)} nach {name} kopiert."
