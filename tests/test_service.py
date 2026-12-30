"""Service without Home Assistant and without a database."""

import asyncio

from influx_logger.ha import HomeAssistantError
from influx_logger.influx_v1 import InfluxRejected, InfluxTooLarge
from influx_logger.service import Service
from influx_logger.writer import Writer
import pytest

from influx_logger import service as module


@pytest.fixture
def service(tmp_path):
    return Service(None, tmp_path, "http://ha", "token")


async def test_history_is_asked_again(service, monkeypatch):
    """After a restart HA answers before its history is ready."""
    monkeypatch.setattr(module, "HISTORY_RETRY", (0.01, 0.01, 0.01))
    calls = []

    async def history(entity_ids, start_iso):
        calls.append(entity_ids)
        if len(calls) < 3:
            service.ha.connected = len(calls) != 2
            raise HomeAssistantError("Unknown command.")
        return {"sensor.a": []}

    service.ha.history = history
    service.ha.connected = True
    task = asyncio.create_task(service._history(["sensor.a"], "2026-01-01"))
    await asyncio.sleep(0.2)
    # Connection lost: it waits instead of giving up
    assert (len(calls), task.done()) == (2, False)
    service.ha.connected = True
    assert await asyncio.wait_for(task, 3) == {"sensor.a": []}
    calls.clear()
    monkeypatch.setattr(service.ha, "history", _fail)
    assert await service._history(["sensor.a"], "2026-01-01") == {}


async def _fail(*_):
    raise HomeAssistantError("Unknown command.")


class Database:
    """Refuses a field of one measurement and requests with too many lines."""

    def __init__(self):
        self.stored = []

    async def write(self, lines):
        if len(lines) > 2:
            raise InfluxTooLarge("too large")
        good = [line for line in lines if "x_str" not in line]
        self.stored += good
        if len(good) < len(lines):
            raise InfluxRejected(
                'partial write: field type conflict: input field "x_str" on'
                ' measurement "a" is type string, already exists as type float'
            )


async def test_refused_fields_and_large_requests():
    database = Database()
    writer = Writer(database, None, None)
    lines = [f'a value={i},x_str="q" {i}' for i in range(5)] + ["b value=9 9"]
    await writer.send(lines)
    assert sorted(set(database.stored)) == [
        *(f"a value={i} {i}" for i in range(5)),
        "b value=9 9",
    ]
    assert "ohne dieses Feld" in writer.rejections["a"][1]
    # The next lines are stored without another refusal
    database.stored.clear()
    writer.rejections.clear()
    await writer.send(['a value=7,x_str="q" 7'])
    assert database.stored == ["a value=7 7"]
    assert writer.rejections == {}
