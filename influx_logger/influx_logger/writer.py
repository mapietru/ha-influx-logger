"""Sends the buffer to InfluxDB and keeps it while the database is away."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
import logging
import time

from .buffer import Buffer
from .influx_v1 import InfluxError, InfluxRejected, InfluxV1, explain_rejection

_LOGGER = logging.getLogger(__name__)

BATCH = 5000
RETRY_SECONDS = (2, 5, 10, 30)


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
        # measurement -> (time, explanation) of refused values
        self.rejections: dict[str, tuple[float, str]] = {}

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
                    await self._send(lines[i : i + BATCH])
                self._buffer.remove_segment(segment)
                _LOGGER.info("%s saved values written to InfluxDB", len(lines))
            if not self._ready:
                await self._on_ready()
                self._ready = True
            while lines := self._buffer.take(BATCH):
                sent = False
                try:
                    await self._send(lines)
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

    async def _send(self, lines: list[str]) -> None:
        try:
            await self._influx.write(lines)
        except InfluxRejected as err:
            measurement, reason = explain_rejection(str(err))
            _LOGGER.warning("InfluxDB refused values: %s", err)
            self.rejections[measurement] = (time.time(), reason)
        self.last_write = time.time()

    def _failed(self, error: str) -> None:
        if self.connected is not False:
            _LOGGER.warning("InfluxDB not usable: %s", error)
        self.connected = False
        self.error = error
        self.down_since = self.down_since or time.time()
        delay = RETRY_SECONDS[min(self._attempt, len(RETRY_SECONDS) - 1)]
        self._attempt += 1
        self.next_try = time.time() + delay
