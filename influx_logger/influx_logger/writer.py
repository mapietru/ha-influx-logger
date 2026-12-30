"""Sends the buffer to InfluxDB and keeps it while the database is away."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
import logging
import time

from .buffer import Buffer
from .influx_v1 import InfluxError, InfluxRejected, InfluxTooLarge, InfluxV1, conflict
from .lineproto import without_field
from .rules import FIELD_BOOL, FIELD_STATE, FIELD_VALUE

_LOGGER = logging.getLogger(__name__)

BATCH = 5000
RETRY_SECONDS = (2, 5, 10, 30)
# A refused field is left out this long before it is tried again
SKIP_SECONDS = 3600


class Writer:
    """Writes about once per second, oldest values first."""

    def __init__(
        self,
        influx: InfluxV1,
        buffer: Buffer,
        on_ready: Callable[[], Awaitable[None]],
    ) -> None:
        self._influx = influx
        self._buffer = buffer
        # Called once after start, when saved values are back in the database
        # and before the first new value is written
        self._on_ready = on_ready
        self._ready = False
        self._attempt = 0
        self._wake = asyncio.Event()
        self.next_try = 0.0
        self.connected: bool | None = None
        self.error = ""
        self.down_since: float | None = None
        self.last_write: float | None = None
        self.written = 0
        # measurement -> (time, explanation) of refused values
        self.rejections: dict[str, tuple[float, str]] = {}
        # (measurement, field) -> time of the refusal
        self._skip: dict[tuple[str, str], float] = {}

    def forget_rejections(self) -> None:
        """Another database can accept what was refused before."""
        self.rejections.clear()
        self._skip.clear()

    def retry_now(self) -> None:
        """Do not wait for the next attempt, for example after new settings."""
        self._attempt = 0
        self.next_try = 0
        self._wake.set()

    async def run(self) -> None:
        """Write until cancelled."""
        while True:
            self._wake.clear()
            if self._influx.connection.complete and time.time() >= self.next_try:
                await self.flush()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), 1)

    async def flush(self) -> bool:
        """Write everything that is waiting. False if the database is away."""
        try:
            if self.connected is not True and not await self._influx.check():
                name = self._influx.connection.database
                raise InfluxError(f"Datenbank „{name}“ fehlt oder ist nicht freigegeben")
            while segment := self._buffer.next_segment():
                lines = await asyncio.to_thread(self._buffer.read_segment, segment)
                for i in range(0, len(lines), BATCH):
                    await self.send(lines[i : i + BATCH])
                self._buffer.remove_segment(segment)
                _LOGGER.info("%s saved values written to InfluxDB", len(lines))
            if not self._ready:
                await self._on_ready()
                self._ready = True
            while lines := self._buffer.take(BATCH):
                sent = False
                try:
                    await self.send(lines)
                    sent = True
                finally:
                    # Also on cancellation, nothing may get lost
                    if not sent:
                        self._buffer.put_back(lines)
        except InfluxError as err:
            self._failed(str(err))
            return False
        if self.connected is not True:
            _LOGGER.info("Connected to InfluxDB %s", self._influx.version)
        self.connected = True
        self.error = ""
        self.down_since = None
        self._attempt = 0
        return True

    async def send(self, lines: list[str]) -> None:
        """Write lines, refused fields are left out."""
        for key, at in list(self._skip.items()):
            if time.time() - at > SKIP_SECONDS:
                del self._skip[key]
            else:
                lines = self._without(lines, *key)
        while lines:
            try:
                await self._influx.write(lines)
                self.written += len(lines)
            except InfluxTooLarge as err:
                if len(lines) == 1:
                    _LOGGER.warning("InfluxDB refused a value: %s", err)
                    self.rejections[""] = (time.time(), str(err))
                    break
                half = len(lines) // 2
                await self.send(lines[:half])
                lines = lines[half:]
                continue
            except InfluxRejected as err:
                _LOGGER.warning("InfluxDB refused values: %s", err)
                refused = conflict(str(err))
                rest = self._without(lines, *refused) if refused else lines
                if refused is None or rest == lines:
                    self.rejections[""] = (time.time(), str(err))
                    break
                # InfluxDB drops the whole point because of one field. Without it
                # the rest can be stored, values written already do not double.
                self._skip[refused] = time.time()
                measurement, field = refused
                main = field in (FIELD_VALUE, FIELD_STATE, FIELD_BOOL)
                self.rejections[measurement] = (
                    time.time(),
                    f"Das Feld „{field}“ hat in InfluxDB einen anderen Typ. "
                    + (
                        "Betroffene Werte wurden nicht gespeichert."
                        if main
                        else "Der Wert wird ohne dieses Feld gespeichert."
                    ),
                )
                lines = rest
                continue
            break
        self.last_write = time.time()

    @staticmethod
    def _without(lines: list[str], measurement: str, field: str) -> list[str]:
        rest = (without_field(line, measurement, field) for line in lines)
        return [line for line in rest if line is not None]

    def _failed(self, error: str) -> None:
        if self.connected is not False:
            _LOGGER.warning("InfluxDB not usable: %s", error)
        self.connected = False
        self.error = error
        self.down_since = self.down_since or time.time()
        delay = RETRY_SECONDS[min(self._attempt, len(RETRY_SECONDS) - 1)]
        self._attempt += 1
        self.next_try = time.time() + delay
