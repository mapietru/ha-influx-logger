"""Steps in old states, and Home Assistant writing into the same database."""

import asyncio
from itertools import pairwise

from conftest import DATABASE, HA_URL, INFLUX_URL, wait_for
import pytest_asyncio
from test_live_care import (
    DAY,
    HOUR,
    NOW,
    SECOND,
    connected,  # noqa: F401
    job,
    preview,
    rows,
    sensor,
    tags,
    write,
)

MINUTE = 60 * SECOND


def plain(found):
    return [(ts, dict(fields)) for ts, _, fields in found]


async def test_steps_for_texts_and_switches(app, ha, influx):
    """As written by Home Assistant before: only changes, sometimes attributes."""
    mode, valve = "sensor.steps_mode", "binary_sensor.steps_valve"
    await ha.state(mode, "Eco", options=["Eco", "Boost"])
    await ha.state(valve, "off")
    start = NOW - 3 * DAY * SECOND
    lines = [
        f'{tags(mode)} state="{"Eco" if i // 2 % 2 else "Boost"}",temp={i}'
        f" {start + i * HOUR}" for i in range(40)
    ]  # fmt: skip
    lines += [
        f'{tags(valve)} state="{"on" if i % 2 else "off"}",value={i % 2}'
        f" {start + i * HOUR}"
        for i in range(30)
    ]
    await write(influx, lines)
    await app.enable(mode)
    await app.enable(valve)
    await asyncio.sleep(1.5)
    before = {name: await rows(influx, name) for name in (mode, valve)}

    plan = await preview(app, "steps", entity=mode, seconds=0)
    # 20 blocks of two values, and maybe one more change to the present value
    assert plan["steps"] in (19, 20) and plan["repeated"] == 0
    assert plan["charts"][0]["points"] and plan["example"] == mode
    assert len(plan["charts"][1]["points"]) > len(plan["charts"][0]["points"])
    assert {text for _, text in plan["texts"]} == {"Eco", "Boost"}
    assert plan["numberless"] == 40
    # Another part of the chart
    there = {"example": mode, "from": start // 10**6, "to": (start + 6 * HOUR) // 10**6}
    part = await preview(app, "steps", entity=mode, seconds=0, **there)
    assert part["shown"] == [6, 8]
    assert await rows(influx, mode) == before[mode]

    done = await job(app, "steps", entity=mode, seconds=0)
    assert f"{plan['steps']} Werte ergänzt" in done["text"]
    after = await rows(influx, mode)
    assert set(map(str, before[mode])) <= set(map(str, after))
    new = [x for x in after if str(x) not in set(map(str, before[mode]))]
    assert len(new) == plan["steps"]
    first = dict(new[0][2])
    assert new[0][0] == start + 2 * HOUR - 1_000_000
    assert first == {"state": "Boost", "logger_repeated": True}
    # The same series, no new one
    assert new[0][1] == before[mode][0][1]
    assert (await preview(app, "steps", entity=mode, seconds=0))["count"] == 0
    assert "fehlen keine" in (await job(app, "steps", entity=mode, seconds=0))["text"]

    entry = next(e for e in await app.get("journal") if e["id"] == done["entry"])
    assert (entry["action"], entry["count"]) == ("steps", plan["steps"])
    taken = await job(app, "undo", id=done["entry"])
    assert f"{plan['steps']} Werte" in taken["text"]
    assert await rows(influx, mode) == before[mode]

    # With repeated values, for all at once
    plan = await preview(app, "steps", entity="", seconds=1800)
    assert {mode, valve} <= {x["id"] for x in plan["affected"]}
    done = await job(app, "steps", entity="", seconds=1800)
    found = plain(await rows(influx, valve))
    times = [ts for ts, _ in found]
    assert max(b - a for a, b in pairwise(times[:80])) <= 1800 * SECOND
    for ts, fields in found:
        if start <= ts < start + 29 * HOUR:
            assert fields["value"] == (ts - start) // HOUR % 2
    await job(app, "undo", id=done["entry"])
    for name in (mode, valve):
        assert await rows(influx, name) == before[name]


async def test_measured_values_are_refused(app, ha, influx):
    power = await sensor(app, ha, "steps_power")
    level, stage = "sensor.steps_level", "sensor.steps_stage"
    start = NOW - 2 * DAY * SECOND
    for entity_id, unit in ((level, 0.5), (stage, 1)):
        await ha.state(entity_id, 1)
        await write(
            influx,
            [f"{tags(entity_id)} value={i % 3 * unit} {start + i * HOUR}"
             for i in range(30)],
        )  # fmt: skip
        await app.enable(entity_id)
    await asyncio.sleep(1.5)
    for entity_id in (power, level):
        refused = await preview(app, "steps", 400, entity=entity_id, seconds=0)
        assert "feste" in refused["error"]
        await job(app, "steps", fails=True, entity=entity_id, seconds=0)
    # Few whole numbers without a unit are states
    plan = await preview(app, "steps", entity=stage, seconds=0)
    # What other tests have written can look like an outage
    assert plan["steps"] and plan["steps"] + plan["unknown"] >= 29
    everything = await preview(app, "steps", entity="", seconds=0)
    ids = {x["id"] for x in everything["affected"]}
    assert stage in ids and not {power, level} & ids
    # An entity that is away does not turn into a state
    await ha.state(power, "unavailable")
    await write(
        influx, [f"{tags(power)} value={i} {start + i * HOUR}" for i in range(30)]
    )
    await preview(app, "steps", 400, entity=power, seconds=0)


async def test_outage_of_home_assistant(app, ha, influx):
    """Nothing was recorded for some hours: the state of that time is unknown."""
    meter = await sensor(app, ha, "steps_meter")
    door = "binary_sensor.steps_door"
    await ha.state(door, "off")
    # Long before the values of other tests, they would hide the outage
    start = NOW - 1400 * DAY * SECOND
    off = range(30 * 12, 36 * 12)
    await write(
        influx,
        [f"{tags(meter)} value={i} {start + i * 5 * MINUTE}"
         for i in range(20 * 288) if i not in off],
    )  # fmt: skip
    hours = (0, 28, 38, 50, 60)
    await write(
        influx,
        [f'{tags(door)} state="{"on" if i % 2 else "off"}",value={i % 2}'
         f" {start + hour * HOUR}" for i, hour in enumerate(hours)],
    )  # fmt: skip
    await app.enable(door)
    await asyncio.sleep(1.5)
    await job(app, "steps", entity=door, seconds=3600)
    found = [
        (ts - start) / HOUR
        for ts, fields in plain(await rows(influx, door))
        if ts < start + 61 * HOUR and fields.get("logger_repeated")
    ]
    # Known until the outage at hour 30, then again from hour 38 on
    assert not [hour for hour in found if 30 <= hour < 38], found
    assert {29, 39} <= set(found)
    assert [round(hour, 3) for hour in found if hour % 1] == [28.0, 50.0, 60.0]


@pytest_asyncio.fixture
async def integration(influx, session, ha):
    """HA's own integration writes into the database of the app."""
    headers = {"Authorization": f"Bearer {ha.token}"}
    path = f"{HA_URL}/api/config/config_entries"

    async def flow(more, data):
        async with session.post(
            f"{path}/flow{more}", json=data, headers=headers
        ) as response:
            return await response.json()

    for entry in await ha.command("config_entries/get", domain="influxdb"):
        await session.delete(f"{path}/entry/{entry['entry_id']}", headers=headers)
    step = await flow("", {"handler": "influxdb"})
    more = "/" + step["flow_id"]
    await flow(more, {"next_step_id": "configure_v1"})
    access = {
        "url": INFLUX_URL, "database": DATABASE, "username": "admin",
        "password": "admin", "verify_ssl": False,
    }  # fmt: skip
    made = await flow(more, access)
    assert made["type"] == "create_entry", made
    yield
    entry = made["result"]["entry_id"]
    await session.delete(f"{path}/entry/{entry}", headers=headers)


async def test_home_assistant_writes_as_well(app, ha, influx, integration):
    """Both in the same database: a notice, no doubled points, steps stay."""
    await app.stop()
    await app.start()

    async def noticed():
        status = await app.get("status")
        return status if status["twin"] else None

    status = await wait_for(noticed)
    (message,) = [m for m in status["messages"] if m["kind"] == "twin"]
    assert DATABASE in message["text"] and not message["problem"]

    entity_id = "sensor.steps_both"
    states = ["Eco", "Boost", "Eco"]
    for state in states:
        await ha.state(entity_id, state, options=["Eco", "Boost"], friendly_name="Beide")
        if state == "Eco" and entity_id not in (await enabled(app)):
            await app.enable(entity_id)
        await asyncio.sleep(0.5)

    async def both():
        # Attributes are only written by Home Assistant
        found = plain(await rows(influx, entity_id))
        marked = [f for _, f in found if "options_str" in f]
        return found if len(marked) >= 3 else None

    found = await wait_for(both)
    times = [ts for ts, _ in found]
    assert len(times) == len(set(times))
    changes = [f for _, f in found if "options_str" in f]
    assert [f["state"] for f in changes][-2:] == ["Boost", "Eco"]
    # The number comes from the app, in the point of Home Assistant
    assert all("value" in f for f in changes[-2:]), found
    assert sum("logger_repeated" in f for _, f in found) >= 2


async def enabled(app):
    return {e["id"] for e in (await app.get("entities")) if e["on"]}


async def test_notice_goes_away(app, ha):
    """The integration is gone, or writes into another database."""
    await app.stop()
    await app.start()
    await asyncio.sleep(7)
    assert not (await app.get("status"))["twin"]


async def test_stopped_in_the_middle(app, ha, influx):
    """Many repeated values, everything is as before after stopping."""
    entity_id = "input_select.steps_long"
    await ha.state(entity_id, "a", options=["a", "b"])
    start = NOW - 900 * DAY * SECOND
    await write(
        influx,
        [f'{tags(entity_id)} state="{"ab"[i % 2]}",value={i % 2} {start + i * HOUR}'
         for i in range(900 * 24 - 2)],
    )  # fmt: skip
    await app.enable(entity_id)
    await asyncio.sleep(1.5)
    before = await rows(influx, entity_id)
    plan = await preview(app, "steps", entity=entity_id, seconds=300)
    # Every five minutes and one right before each change
    assert plan["count"] >= 12 * 900 * 24 * 0.95, plan
    body = {"kind": "steps", "entity": entity_id, "seconds": 300}
    await app.request("POST", "job", body)

    async def started():
        found = await influx.rows(entity_id, 'count("logger_repeated")')
        return found and found[0]["count"] > 1000

    await wait_for(started)
    await app.request("POST", "job/cancel", {})

    async def over():
        found = (await app.get("job"))["job"]
        return found if found["state"] != "running" else None

    assert (await wait_for(over, 60))["state"] == "cancelled"
    assert await rows(influx, entity_id) == before
