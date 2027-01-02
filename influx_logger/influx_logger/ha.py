"""Connection to Home Assistant, public WebSocket and REST API only."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
import itertools
import logging
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

RETRY_SECONDS = (1, 2, 5, 10)
EVENTS = (
    "state_changed",
    "entity_registry_updated",
    "label_registry_updated",
    "device_registry_updated",
    "area_registry_updated",
    "floor_registry_updated",
    "automation_triggered",
    "script_started",
)

# "entity id=last_updated,last_reported;" for each entity, times in seconds
_REPORT_TEMPLATE = (
    "{% for e in ids %}{% set s = states[e] %}{% if s %}{{ e }}="
    "{{ s.last_updated.isoformat() }},{{ s.last_reported.isoformat() }};"
    "{% endif %}{% endfor %}"
)


class HomeAssistantError(Exception):
    """A request to Home Assistant failed."""


class NotConnected(HomeAssistantError):
    """No answer, maybe there is one later."""


def to_ns(value: str) -> int:
    """ISO time to nanoseconds without rounding errors."""
    moment = datetime.fromisoformat(value)
    return (int(moment.timestamp()) * 1_000_000 + moment.microsecond) * 1000


class HomeAssistant:
    """Keeps the connection open and passes events on."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        token: str,
        on_connect: Callable[[], Awaitable[None]],
        on_event: Callable[[dict[str, Any]], None],
        on_disconnect: Callable[[], None],
    ) -> None:
        self._session = session
        self._base = base_url.rstrip("/")
        self._token = token
        self._on_connect = on_connect
        self._on_event = on_event
        self._on_disconnect = on_disconnect
        self._socket: aiohttp.ClientWebSocketResponse | None = None
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._ids = itertools.count(1)
        self.connected = False
        self.error = "Verbindung wird aufgebaut"

    async def run(self) -> None:
        """Connect and reconnect until cancelled."""
        attempt = 0
        while True:
            try:
                await self._session_loop()
            except (
                aiohttp.ClientError,
                HomeAssistantError,
                OSError,
                TimeoutError,
            ) as err:
                self.error = str(err) or type(err).__name__
                _LOGGER.warning("Home Assistant not reachable: %s", self.error)
            finally:
                attempt = 0 if self.connected else attempt
                self._closed()
            await asyncio.sleep(RETRY_SECONDS[min(attempt, len(RETRY_SECONDS) - 1)])
            attempt += 1

    def _closed(self) -> None:
        was_connected, self.connected = self.connected, False
        self._socket = None
        for future in self._pending.values():
            if not future.done():
                future.set_exception(NotConnected("Verbindung getrennt"))
        self._pending.clear()
        if was_connected:
            self._on_disconnect()

    async def _session_loop(self) -> None:
        # The Supervisor offers the socket at another path than HA itself
        path = "/websocket" if self._base.endswith("/core") else "/api/websocket"
        async with self._session.ws_connect(
            self._base + path, heartbeat=30, max_msg_size=0
        ) as socket:
            message = await socket.receive_json(timeout=10)
            if message["type"] == "auth_required":
                await socket.send_json({"type": "auth", "access_token": self._token})
                message = await socket.receive_json(timeout=10)
            if message["type"] != "auth_ok":
                raise HomeAssistantError("Anmeldung an Home Assistant abgelehnt")
            self._socket = socket
            reader = asyncio.create_task(self._read(socket))
            try:
                for event in EVENTS:
                    await self.command("subscribe_events", event_type=event)
                await self._on_connect()
                self.connected = True
                self.error = ""
                _LOGGER.info("Connected to Home Assistant")
                await reader
                self.error = "Verbindung getrennt"
            finally:
                reader.cancel()

    async def _read(self, socket: aiohttp.ClientWebSocketResponse) -> None:
        async for message in socket:
            if message.type is not aiohttp.WSMsgType.TEXT:
                break
            data = message.json()
            if data["type"] == "event":
                try:
                    self._on_event(data["event"])
                except Exception:
                    _LOGGER.exception("Event could not be processed")
            elif data["type"] == "result":
                future = self._pending.pop(data["id"], None)
                if future and not future.done():
                    if data["success"]:
                        future.set_result(data["result"])
                    else:
                        future.set_exception(
                            HomeAssistantError(data["error"].get("message", "Fehler"))
                        )
        # Requests that still wait would otherwise hang until their timeout
        for future in self._pending.values():
            if not future.done():
                future.set_exception(NotConnected("Verbindung getrennt"))

    async def command(self, kind: str, **data: Any) -> Any:
        """Send a WebSocket command and wait for its result."""
        if self._socket is None or self._socket.closed:
            raise NotConnected("Home Assistant ist nicht verbunden")
        number = next(self._ids)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[number] = future
        try:
            await self._socket.send_json({"id": number, "type": kind, **data})
            return await asyncio.wait_for(future, 60)
        except (TimeoutError, ConnectionError) as err:
            raise NotConnected("Home Assistant antwortet nicht") from err
        finally:
            self._pending.pop(number, None)

    async def _post(self, path: str, data: dict[str, Any]) -> str:
        try:
            async with self._session.post(
                self._base + "/api" + path,
                json=data,
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                body = await response.text()
                if response.status >= 400:
                    raise HomeAssistantError(f"HTTP {response.status}: {body[:200]}")
                return body
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            raise HomeAssistantError(str(err) or type(err).__name__) from err

    async def last_reported(self, entity_ids: list[str]) -> dict[str, tuple[int, int]]:
        """Times of the last change and the last report of each entity.

        HA does not send unchanged reports to outside programs, only a template
        shows their time.
        """
        body = await self._post(
            "/template",
            {"template": _REPORT_TEMPLATE, "variables": {"ids": entity_ids}},
        )
        result = {}
        for part in body.split(";"):
            entity_id, _, times = part.strip().partition("=")
            if times:
                updated, _, reported = times.partition(",")
                result[entity_id] = (to_ns(updated), to_ns(reported))
        return result

    async def set_state(
        self, entity_id: str, state: str, attributes: dict[str, Any]
    ) -> None:
        """Create or update a simple state."""
        await self._post(
            f"/states/{entity_id}", {"state": state, "attributes": attributes}
        )

    async def history(
        self, entity_ids: list[str], start_iso: str, end_iso: str | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        """All recorded states of a period, compressed format."""
        end = {"end_time": end_iso} if end_iso else {}
        return await self.command(
            "history/history_during_period",
            start_time=start_iso,
            **end,
            entity_ids=entity_ids,
            include_start_time_state=False,
            significant_changes_only=False,
            minimal_response=False,
            no_attributes=False,
        )
