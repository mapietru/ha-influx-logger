"""The whole app against a real Home Assistant and a real InfluxDB 1.x."""

import asyncio
import itertools
import time

from conftest import DATABASE, HA_URL, INFLUX_URL, wait_for
from influx_logger.influx_v1 import Connection, InfluxV1
import pytest


async def eventually(influx, measurement, expected, timeout=15):
    """Wait until exactly these values are stored."""
    found = []

    async def check():
        found[:] = [row["value"] for row in await influx.changes(measurement)]
        return found == expected

    try:
        await wait_for(check, timeout)
    except AssertionError:
        assert found == expected
        raise


def now_ms():
    return int(time.time() * 1000)


async def values(app, entity_id, minutes=60):
    end = now_ms() + 1000
    start = end - minutes * 60_000
    return await app.get(f"entities/{entity_id}/values?from={start}&to={end}")


async def test_connection_setup(app, influx):
    assert (await app.get("status"))["configured"] is False
    test = "settings/connection/test"
    wrong = await app.request("POST", test, app.access(password="wrong"), 502)
    assert "authorization failed" in wrong["error"]
    away = await app.request("POST", test, app.access(url="http://127.0.0.1:1"), 502)
    assert "InfluxDB" in away["error"]
    assert (await app.request("POST", test, app.access()))["exists"] is False
    created = await app.request("POST", test, app.access(create=True))
    assert created["exists"] is True
    assert created["version"].startswith("1.")
    await app.request("PUT", "settings/connection", app.access())

    async def connected():
        return (await app.get("status"))["influx"]["connected"]

    await wait_for(connected)
    settings = await app.get("settings")
    assert "password" not in settings["connection"]
    assert settings["connection"]["has_password"] is True
    # The stored password must not be sent to another server
    other = app.access(url="http://127.0.0.1:1", password="")
    assert "Passwort" in (await app.request("POST", test, other, 400))["error"]


async def test_only_ingress_and_json(app, session):
    url = f"http://127.0.0.1:{app.port}/api/enable-list"
    async with session.post(url, data="text=sensor.a") as response:
        assert response.status == 415


async def test_switch_without_unique_id(app, ha, influx):
    await ha.state("sensor.simple", 5, friendly_name="Einfach, Küche")
    await app.enable("sensor.simple")
    await eventually(influx, "sensor.simple", [5])
    for state in (5, 6, 6, "unavailable", 6, 7.5):
        await ha.state("sensor.simple", state, friendly_name="Einfach, Küche")
    await eventually(influx, "sensor.simple", [5, 6, 6, 7.5])
    row = (await influx.rows("sensor.simple"))[0]
    assert {k: v for k, v in row.items() if k != "time"} == {
        "value": 5,
        "domain": "sensor",
        "entity_id": "simple",
        "friendly_name": "Einfach, Küche",
    }
    await app.enable("sensor.simple", False)
    await ha.state("sensor.simple", 8)
    await asyncio.sleep(2)
    assert await influx.values("sensor.simple") == [5, 6, 6, 7.5]


async def test_label_in_home_assistant(app, ha, influx):
    await app.enable("input_boolean.lampe")
    labels = await ha.command("config/label_registry/list")
    label = next(x["label_id"] for x in labels if x["name"] == "Influx")
    entry = await ha.command(
        "config/entity_registry/get", entity_id="input_boolean.lampe"
    )
    assert entry["labels"] == [label]

    async def is_on(entity_id, on):
        found = {e["id"]: e for e in await app.get("entities")}
        return found[entity_id]["on"] is on

    # Set in HA, the app follows at runtime
    await ha.labels("input_boolean.start", [label])
    await wait_for(lambda: is_on("input_boolean.start", True))
    found = {e["id"]: e for e in await app.get("entities")}
    assert found["input_boolean.start"]["recent"] > 0
    await eventually(influx, "input_boolean.start", [0])
    await ha.labels("input_boolean.start", [])
    await wait_for(lambda: is_on("input_boolean.start", False))
    # Another label survives the switch of the app
    other = await ha.command("config/label_registry/create", name="Anderes")
    await ha.labels("input_boolean.lampe", [label, other["label_id"]])
    await app.enable("input_boolean.lampe", False)
    entry = await ha.command(
        "config/entity_registry/get", entity_id="input_boolean.lampe"
    )
    assert entry["labels"] == [other["label_id"]]


async def test_who_changed_it(app, ha, influx):
    await app.enable("input_boolean.lampe")
    await asyncio.sleep(0.1)
    await ha.call("input_boolean.turn_on", entity_id="input_boolean.start")
    await asyncio.sleep(0.3)
    await ha.call("script.aus")
    await asyncio.sleep(0.3)
    await ha.call("input_boolean.turn_on", entity_id="input_boolean.lampe")

    async def rows():
        found = await influx.rows("input_boolean.lampe")
        # Right before each change stands the old value, so that it is a step
        steps = [row for row in found if "logger_repeated" in row]
        found = [row for row in found if "logger_repeated" not in row]
        return found if steps and len(found) >= 5 else None

    found = (await wait_for(rows))[-3:]
    assert [(r["value"], r["state"], r["logger_changed_by"]) for r in found] == [
        (1, "on", "automation.lampe_folgt_start"),
        (0, "off", "script.aus"),
        (1, "on", "Tester"),
    ]


async def test_repeat_after_time(app, ha, influx):
    await ha.state("sensor.standby", 7)
    await app.enable("sensor.standby")
    await app.rules("sensor.standby", repeat_min=0.05)
    await asyncio.sleep(10)
    rows = await influx.rows("sensor.standby")
    assert 3 <= len(rows) <= 5
    assert [r.get("logger_repeated") for r in rows][:3] == [None, True, True]
    gaps = [b["time"] - a["time"] for a, b in itertools.pairwise(rows)]
    assert set(gaps) == {3_000_000_000}
    await app.rules("sensor.standby")
    await asyncio.sleep(1.5)
    count = len(await influx.values("sensor.standby"))
    await asyncio.sleep(5)
    assert len(await influx.values("sensor.standby")) == count


async def test_outage_of_a_whole_source(app, ha, influx):
    """KNX tunnel or MQTT broker away: many entities at once, all come back."""
    names = [f"sensor.bus_{i}" for i in range(20)]

    async def everyone(states):
        await asyncio.gather(
            *(ha.state(n, s) for n, s in zip(names, states, strict=True))
        )

    values_before = list(range(20))
    await everyone(values_before)
    for name in names:
        await app.rules(name, repeat_min=0.05)
        await app.enable(name)
    await asyncio.sleep(5)
    await everyone(["unavailable"] * 20)
    await asyncio.sleep(3)
    before = {name: await influx.values(name) for name in names}
    assert min(map(len, before.values())) >= 2
    await asyncio.sleep(7)
    # No invented values while the source is away
    assert {name: await influx.values(name) for name in names} == before
    # Half of them return with the same value, the others with a new one
    returned = [i if i % 2 else i + 100 for i in range(20)]
    back = time.time_ns()
    await everyone(returned)
    await asyncio.sleep(5)
    for name, value in zip(names, returned, strict=True):
        rows = await influx.rows(name, '"value","logger_repeated"')
        found = [row for row in rows if row["time"] >= back]
        assert {row["value"] for row in found} == {value}
        assert "logger_repeated" not in found[0]
        assert found[1]["logger_repeated"] is True
        assert found[0]["time"] - rows[-len(found) - 1]["time"] > 9e9
        await app.enable(name, False)


async def test_every_received_value(app, ha, influx):
    await ha.state("sensor.steady", 20)
    await app.enable("sensor.steady")
    await app.rules("sensor.steady", mode="all")
    await asyncio.sleep(2)
    before = len(await influx.values("sensor.steady"))
    for _ in range(6):
        await ha.state("sensor.steady", 20)
        await asyncio.sleep(1.3)
    await ha.state("sensor.steady", 21)
    await asyncio.sleep(3)
    found = await influx.values("sensor.steady")
    assert found[before:] == [20] * 6 + [21]


async def test_attributes_and_limits(app, ha, influx):
    await ha.state("climate.room", "heat", current_temperature=20.5, hvac_action="idle")
    chosen = ["current_temperature", "hvac_action"]
    await app.rules("climate.room", attributes=chosen)
    await app.enable("climate.room")
    await ha.state("climate.room", "heat", current_temperature=21, hvac_action="heating")

    async def rows():
        found = await influx.rows("climate.room")
        return found if len(found) == 2 else None

    last = (await wait_for(rows))[1]
    assert (last["state"], last["current_temperature"], last["hvac_action_str"]) == (
        "heat",
        21,
        "heating",
    )
    view = await values(app, "climate.room")
    # Without a fixed list only the user assigns numbers
    assert view["summary"]["last"] | {"t": 0} == {"t": 0, "v": None, "s": "heat"}
    detail = await app.get("entities/climate.room")
    assert detail["attributes"] == [
        {"name": "current_temperature", "value": 21, "on": True, "common": False},
        {"name": "hvac_action", "value": "heating", "on": True, "common": False},
    ]
    assert (detail["kind"], detail["numbers"]) == ("text", {"heat": None})
    await ha.state("sensor.limited", 3)
    await app.enable("sensor.limited")
    await app.rules("sensor.limited", max_value=60, decimals=1)
    for state in (85, 4.123):
        await ha.state("sensor.limited", state)
    await eventually(influx, "sensor.limited", [3, 4.1])


async def test_rename_keeps_the_curve(app, ha, influx):
    await ha.command(
        "config/entity_registry/update",
        entity_id="input_boolean.lampe",
        new_entity_id="input_boolean.lampe_neu",
    )

    async def renamed():
        found = {e["id"]: e for e in await app.get("entities")}
        return found.get("input_boolean.lampe_neu", {}).get("renamed")

    await wait_for(renamed)
    before = [r["value"] for r in await influx.changes("input_boolean.lampe")]
    await ha.call("input_boolean.turn_off", entity_id="input_boolean.lampe_neu")
    await eventually(influx, "input_boolean.lampe", [*before, 0])
    detail = await app.get("entities/input_boolean.lampe_neu")
    assert detail["renamed_from"] == "input_boolean.lampe"
    # One series only, the tags stay as well
    tags = await influx.query(
        'SHOW TAG VALUES FROM "input_boolean.lampe" WITH KEY = "entity_id"'
    )
    assert [row[1] for row in tags[0]["values"]] == ["lampe"]
    await app.request("POST", "entities/input_boolean.lampe_neu/rename", {"keep": False})
    await ha.call("input_boolean.turn_on", entity_id="input_boolean.lampe_neu")
    await eventually(influx, "input_boolean.lampe_neu", [1])


async def test_view_correct_delete_undo(app, influx):
    base = (now_ms() - 600_000) * 1_000_000
    lines = [
        f"sensor.simple,domain=sensor,entity_id=x value={i} {base + i}" for i in range(20)
    ]
    # Same time in another series and a migrated point with a tag of its own
    lines.append(f"sensor.simple,domain=sensor,entity_id=y value=99 {base + 5}")
    lines.append(f"sensor.simple,domain=sensor,source=iobroker value=7,n=3i {base + 30}")
    await influx.query('DROP MEASUREMENT "sensor.simple"')
    await influx.write("\n".join(lines))
    everything = await influx.rows("sensor.simple")
    path = "entities/sensor.simple"

    view = await values(app, "sensor.simple")
    summary = view["summary"]
    assert (summary["count"], summary["min"], summary["max"]) == (22, 0, 99)
    assert (summary["first"]["v"], summary["last"]["v"]) == (0, 7)
    assert view["points"][0]["kind"] == "aus iobroker"
    assert view["points"][0]["time"] == str(base + 30)

    # Delete one of two points with the same time, and the one with fewer tags
    chosen = [p for p in view["points"] if p["value"] == 99 or p["extra"].get("n") == 3]
    points = [{"time": p["time"], "tags": p["tags"]} for p in chosen]
    result = await app.request("POST", f"{path}/delete", {"points": points})
    assert result["count"] == 2
    assert await influx.values("sensor.simple") == list(range(20))

    # Correct
    target = {"time": str(base + 3), "tags": {"domain": "sensor", "entity_id": "x"}}
    await app.request("POST", f"{path}/correct", target | {"values": {"": "3,5"}})
    assert (await influx.values("sensor.simple"))[3] == 3.5
    view = await values(app, "sensor.simple")
    assert next(p for p in view["points"] if p["value"] == 3.5)["kind"] == "korrigiert"
    wrong = target | {"values": {"": "x"}}
    error = await app.request("POST", f"{path}/correct", wrong, 400)
    assert error["error"] == "Bitte eine Zahl eingeben."

    # Delete a range
    minute = {"from": base // 1_000_000 - 1000, "to": base // 1_000_000 + 1000}
    result = await app.request("POST", f"{path}/delete", minute)
    assert result["count"] == 20
    assert await influx.values("sensor.simple") == []
    await app.request("POST", f"{path}/delete", minute, 400)

    # Undo everything, newest first, the data is identical afterwards
    for _ in range(3):
        journal = (await values(app, "sensor.simple"))["journal"]
        await app.request("POST", f"{path}/undo", {"entry": journal[0]["id"]})
    key = lambda row: sorted(row.items(), key=str)  # noqa: E731
    assert sorted(await influx.rows("sensor.simple"), key=key) == sorted(
        everything, key=key
    )
    kinds = await influx.query('SHOW FIELD KEYS FROM "sensor.simple"')
    assert ["n", "integer"] in kinds[0]["values"]


async def test_long_range_shows_spike(app, influx):
    now = now_ms() * 1_000_000
    minute = 60 * 1_000_000_000
    lines = [
        f"sensor.long value={85 if i == 7777 else 3 + i % 3} {now - i * minute}"
        for i in range(1, 25_001)
    ]
    for i in range(0, len(lines), 5000):
        await influx.write("\n".join(lines[i : i + 5000]))
    await app.request("POST", "enable-list", {"text": "- sensor.long\n- sensor.missing"})
    detail = await app.request(
        "PUT", "entities/sensor.limited", {"rules": {}, "measurement": "sensor.long"}
    )
    assert detail["measurement"] == "sensor.long"
    view = await values(app, "sensor.limited", minutes=60 * 24 * 30)
    assert view["summary"]["count"] == 25_000
    assert len(view["points"]) == 100
    assert len(view["chart"]) <= 1100
    assert max(value for _, value in view["chart"]) == 85
    # More points than one portion
    whole = {"from": now // 1_000_000 - 86_400_000 * 30, "to": now // 1_000_000}
    path = "entities/sensor.limited"
    assert (await app.request("POST", f"{path}/delete", whole))["count"] == 25_000
    entry = (await values(app, "sensor.limited"))["journal"][0]["id"]
    assert (await app.request("POST", f"{path}/undo", {"entry": entry}))[
        "count"
    ] == 25_000
    assert len(await influx.values("sensor.long")) == 25_000
    await app.rules("sensor.limited")


async def test_database_outage_memory_only(app, ha, influx):
    await ha.state("sensor.outage", 1)
    await app.enable("sensor.outage")
    await eventually(influx, "sensor.outage", [1])
    await app.influx.unplug()
    for state in range(2, 12):
        await ha.state("sensor.outage", state)
        await asyncio.sleep(0.2)

    async def buffered():
        status = await app.get("status")
        return status["influx"]["connected"] is False and status["buffer"]["memory"] >= 10

    await wait_for(buffered)
    assert list((app.folder / "buffer").iterdir()) == []
    await app.influx.plug()
    await eventually(influx, "sensor.outage", list(range(1, 12)), timeout=40)
    rows = await influx.rows("sensor.outage")
    assert all(b["time"] - a["time"] > 150_000_000 for a, b in itertools.pairwise(rows))
    status = await app.get("status")
    assert status["buffer"]["memory"] == 0
    assert status["influx"]["connected"] is True


async def test_stop_during_outage_uses_disk(app, ha, influx):
    before = await influx.values("sensor.outage")
    await app.influx.unplug()
    for state in (20, 21, 22):
        await ha.state("sensor.outage", state)
    await asyncio.sleep(1)
    assert await app.stop() < 8
    assert len(list((app.folder / "buffer").iterdir())) == 1
    # Still away after the start, then back
    await app.start()
    await ha.state("sensor.outage", 23)
    await asyncio.sleep(1)
    await app.influx.plug()
    await eventually(influx, "sensor.outage", [*before, 20, 21, 22, 23], timeout=40)
    assert list((app.folder / "buffer").iterdir()) == []


async def test_full_memory_uses_disk(app, ha, influx):
    before = await influx.values("sensor.outage")
    await app.stop()
    await app.influx.unplug()
    await app.start(MEMORY_LIMIT="10")
    for state in range(100, 125):
        await ha.state("sensor.outage", state)

    async def on_disk():
        return (await app.get("status"))["buffer"]["disk"] >= 20

    await wait_for(on_disk)
    await app.influx.plug()
    await eventually(influx, "sensor.outage", [*before, *range(100, 125)], timeout=40)
    assert list((app.folder / "buffer").iterdir()) == []


@pytest.mark.parametrize("kill", [False, True])
async def test_gap_is_filled_from_history(app, ha, influx, kill):
    entity = "sensor.gap_kill" if kill else "sensor.gap"
    await ha.state(entity, 1)
    await app.enable(entity)
    await eventually(influx, entity, [1])
    await app.stop(kill=kill)
    for state in (2, "unavailable", 3, 4):
        await ha.state(entity, state)
        await asyncio.sleep(0.2)
    await app.start()
    await asyncio.sleep(0.5)
    await ha.state(entity, 5)
    await eventually(influx, entity, [1, 2, 3, 4, 5], timeout=40)
    # Times from the history must not cause a second point next to the first
    await asyncio.sleep(3)
    assert await influx.values(entity) == [1, 2, 3, 4, 5]


async def test_deleted_value_does_not_come_back(app, ha, influx):
    await ha.state("sensor.gap", 85)
    await eventually(influx, "sensor.gap", [1, 2, 3, 4, 5, 85])
    point = (await values(app, "sensor.gap"))["points"][0]
    body = {"points": [{"time": point["time"], "tags": point["tags"]}]}
    await app.request("POST", "entities/sensor.gap/delete", body)
    await app.stop()
    await app.start()
    await asyncio.sleep(16)
    assert await influx.values("sensor.gap") == [1, 2, 3, 4, 5]


async def test_lost_connection_to_home_assistant(app, ha, influx):
    before = await influx.values("sensor.gap")
    await app.ha.unplug()
    for state in (30, 31):
        await ha.state("sensor.gap", state)
        await asyncio.sleep(0.2)
    await asyncio.sleep(1)
    assert (await app.get("status"))["ha"]["connected"] is False
    await app.ha.plug()
    await eventually(influx, "sensor.gap", [*before, 30, 31], timeout=40)


async def test_type_conflict_is_shown_and_does_not_block(app, ha, influx):
    await influx.write('sensor.conflict value="text"')
    await ha.state("sensor.conflict", 1)
    await ha.state("sensor.healthy", 1)
    await app.enable("sensor.conflict")
    await app.enable("sensor.healthy")
    for state in range(2, 6):
        await ha.state("sensor.conflict", state)
        await ha.state("sensor.healthy", state)
    await eventually(influx, "sensor.healthy", [1, 2, 3, 4, 5])
    status = await app.get("status")
    assert [r["measurement"] for r in status["rejections"]] == ["sensor.conflict"]
    assert status["buffer"]["memory"] == 0


async def test_conflict_of_an_attribute_keeps_the_value(app, ha, influx):
    await influx.write("sensor.position,entity_id=position place_str=1")
    await ha.state("sensor.position", 1, place="top", note='a,b="c" d')
    await app.rules("sensor.position", attributes="all")
    await app.enable("sensor.position")
    for state in (2, 3):
        await ha.state("sensor.position", state, place="low", note='a,b="c" d')
    await eventually(influx, "sensor.position", [1, 2, 3])
    rows = await influx.rows("sensor.position")
    assert rows[-1]["note_str"] == 'a,b="c" d'
    refused = {
        r["measurement"]: r["text"] for r in (await app.get("status"))["rejections"]
    }
    assert "ohne dieses Feld" in refused["sensor.position"]


async def test_store_as(app, ha, influx):
    entity = "binary_sensor.store"
    await ha.state(entity, "on")
    await app.enable(entity)
    # Without the pauses there may be no room for the step (2 ms)
    await app.rules(entity, store="bool")
    await asyncio.sleep(0.05)
    await ha.state(entity, "off")
    await app.rules(entity, store="number")
    await asyncio.sleep(0.05)
    await ha.state(entity, "on")
    await app.rules(entity, store="text")

    async def rows():
        found = await influx.changes(entity, '"value","value_bool","state"')
        return found if len(found) == 6 else None

    found = [{k: v for k, v in r.items() if k != "time"} for r in await wait_for(rows)]
    # After each change of the option the present state is written once more
    assert found == [
        {"value": 1, "state": "on"},
        {"value_bool": True},
        {"value_bool": False},
        {"value": 0},
        {"value": 1},
        {"state": "on"},
    ]
    view = await values(app, entity)
    # A point with a text shows the text, also without a number
    assert [value for _, value in view["chart"]] == ["on", 1, 1, 0, 0, 0, 1, "on"]
    assert view["summary"]["count"] == 8
    point = next(p for p in view["points"] if p["value"] == 0)
    change = {"time": point["time"], "tags": point["tags"], "values": {"": "1"}}
    await app.request("POST", f"entities/{entity}/correct", change)
    view = await values(app, entity)
    assert [value for _, value in view["chart"]].count(0) == 2
    await app.request(
        "POST", f"entities/{entity}/undo", {"entry": view["journal"][0]["id"]}
    )
    view = await values(app, entity)
    # A point with a text shows the text, also without a number
    assert [value for _, value in view["chart"]] == ["on", 1, 1, 0, 0, 0, 1, "on"]


async def test_numbers_for_texts(app, ha, influx):
    entity = "sensor.machine"
    options = ["idle", "run", "done"]
    await ha.state(entity, "run", options=options)
    # Looking at an entity assigns nothing yet, but shows what would happen
    detail = await app.get(f"entities/{entity}")
    assert detail["numbers"] == {"idle": 0, "run": 1, "done": 2}
    assert detail["written"] == {"state": "run", "value": 1}
    await app.enable(entity)
    await ha.state(entity, "done", options=options)
    await eventually(influx, entity, [1, 2])
    numbers = {"idle": 0, "run": 10, "done": None}
    body = {"rules": {}, "measurement": None, "numbers": numbers}
    await app.request("PUT", f"entities/{entity}", body)
    for state in ("run", "broken", "done"):
        await ha.state(entity, state, options=options)
    # "done" is text only by the user, "broken" is not in the list
    await eventually(influx, entity, [1, 2, 10])
    await asyncio.sleep(2)
    rows = await influx.changes(entity, '"value","state"')
    assert [r["state"] for r in rows] == ["run", "done", "done", "run", "broken", "done"]
    assert (await app.get(f"entities/{entity}"))["numbers"] == numbers | {"broken": None}
    await app.stop()
    await app.start()
    assert (await app.get(f"entities/{entity}"))["numbers"] == numbers | {"broken": None}


async def test_stored_numbers_follow_the_map(app, ha, influx):
    """The chart shows the text, stored numbers are adapted on request."""
    entity = "sensor.mode"
    path = f"entities/{entity}"
    for i, state in enumerate(("Aus", "Eco", "Aus")):
        await ha.state(entity, state)
        if not i:
            await app.enable(entity)
            await eventually(influx, entity, [0])
    await eventually(influx, entity, [0, 0])
    before = await influx.changes(entity, '"value","state"')
    assert [r["state"] for r in before] == ["Aus", "Eco", "Aus"]
    # The steps before each change get the new number as well
    old = len(await influx.rows(entity, '"state"'))
    assert old == 5
    assert (await app.get(f"{path}/numbers"))["count"] == 0

    body = {"rules": {}, "measurement": None, "numbers": {"Aus": 5, "Eco": 6}}
    await app.request("PUT", path, body)
    # The present state is written with its new number
    await eventually(influx, entity, [0, 0, 5])
    view = await values(app, entity)
    texts = [value for _, value in view["chart"]]
    assert texts == ["Aus", "Aus", "Eco", "Eco", "Aus", "Aus"]
    assert (await app.get(f"{path}/numbers"))["count"] == old
    assert (await app.request("POST", f"{path}/numbers", {}))["count"] == old
    assert await influx.values(entity) == [5, 5, 6, 6, 5, 5]
    assert (await app.get(f"{path}/numbers"))["count"] == 0

    entry = (await values(app, entity))["journal"][0]
    assert (entry["action"], entry["count"]) == ("map", old)
    await app.request("POST", f"{path}/undo", {"entry": entry["id"]})
    assert (await influx.changes(entity, '"value","state"'))[:3] == before
    await app.enable(entity, False)

    # Many points without a number, mixed with others and another series
    start = (now_ms() - 86_400_000) * 1_000_000
    lines = [
        f'{entity},entity_id=x state="{("Aus", "Eco", "Party")[i % 3]}" {start + i}'
        for i in range(1500)
    ]
    lines.append(f'{entity},entity_id=y state="Party",power=3i {start + 6}')
    await influx.write("\n".join(lines))
    many = await influx.rows(entity)
    changed = (await app.request("POST", f"{path}/numbers", {}))["count"]
    assert changed > 1000
    entries = (await app.get(f"{path}/values?from=0&to=1&all=1"))["journal"]
    await app.request("POST", f"{path}/undo", {"entry": entries[0]["id"]})
    order = lambda row: sorted(row.items(), key=str)  # noqa: E731
    found = await influx.rows(entity)
    assert sorted(found, key=order) == sorted(many, key=order)
    left = (await app.get(f"{path}/values?from=0&to=1&all=1"))["journal"]
    assert [e["id"] for e in left] == [e["id"] for e in entries[1:]]


async def test_numbers_are_determined_again(app, ha, influx):
    """Numbers of version 0.2.0, which only knew English words."""
    entity = "sensor.old_numbers"
    await ha.state(entity, "Aus")
    await app.enable(entity)
    old = {"Aus": 2, "An": 3, "Eco": 4}
    body = {"rules": {}, "measurement": None, "numbers": old}
    await app.request("PUT", f"entities/{entity}", body)
    await asyncio.sleep(0.05)
    await ha.state(entity, "An")
    await eventually(influx, entity, [0, 2, 3])
    found = {p["id"]: p for p in await app.get("numbers")}
    # A number for an unknown text may be a choice of the user, so it stays
    assert found[entity]["old"] == old
    assert found[entity]["new"] == {"Aus": 0, "An": 1, "Eco": 4}
    result = await app.request("POST", "numbers", {"ids": [entity], "stored": True})
    # Aus with 2, its step, An with 3
    assert result == {"entities": 1, "count": 3}
    assert entity not in {p["id"] for p in await app.get("numbers")}
    assert (await influx.values(entity))[:4] == [0, 0, 0, 1]
    await app.enable(entity, False)


async def test_attribute_in_chart_and_correction(app, ha, influx):
    entity = "sensor.meter"
    path = f"entities/{entity}"
    await ha.state(entity, 0)
    base = (now_ms() - 600_000) * 1_000_000
    second = 1_000_000_000
    lines = [
        f'{entity},entity_id=meter value={i},power={i * 10},phase_str="L{i}"'
        f" {base + i * second}"
        for i in range(6)
    ]
    # A point without the attribute
    lines.append(f"{entity},entity_id=meter value=99 {base + 6 * second}")
    await influx.write("\n".join(lines))
    original = await influx.rows(entity)

    async def view(**query):
        start, end = base // 1_000_000 - 1000, base // 1_000_000 + 60_000
        query = {"from": start, "to": end} | query
        text = "&".join(f"{key}={value}" for key, value in query.items())
        return await app.get(f"{path}/values?{text}")

    found = await view()
    assert (found["field"], found["fields"]) == ("", ["phase", "power"])
    assert found["summary"]["count"] == found["listed"] == 7
    found = await view(field="power")
    assert [value for _, value in found["chart"]] == [0, 10, 20, 30, 40, 50]
    assert (found["summary"]["min"], found["summary"]["max"]) == (0, 50)
    assert [p["shown"] for p in found["points"]] == [50, 40, 30, 20, 10, 0]
    found = await view(field="phase")
    assert [value for _, value in found["chart"]] == [f"L{i}" for i in range(6)]
    # Unknown attribute: back to the value
    assert (await view(field="gone"))["field"] == ""

    # A marked part, a limit, and everything from the first to the last value
    mark = {"mark_from": base // 1_000_000 + 900, "mark_to": base // 1_000_000 + 3100}
    found = await view(field="power", **mark)
    assert [p["shown"] for p in found["points"]] == [30, 20, 10]
    assert (found["listed"], found["summary"]["count"]) == (3, 6)
    found = await view(limit=2)
    assert ([p["value"] for p in found["points"]], found["listed"]) == ([99, 5], 7)
    found = await app.get(f"{path}/values?from=0&to=1&all=1&field=power")
    assert (found["from"], found["to"]) == (
        base // 1_000_000,
        (base + 5 * second) // 1_000_000,
    )
    assert found["summary"]["count"] == 6

    # Several values of one point at once, the types stay
    target = {"time": str(base + second), "tags": {"entity_id": "meter"}}
    change = target | {"values": {"": "1,5", "power": "7", "phase_str": "L9"}}
    await app.request("POST", f"{path}/correct", change)
    row = (await influx.rows(entity))[1]
    assert (row["value"], row["power"], row["phase_str"]) == (1.5, 7, "L9")
    wrong = target | {"values": {"power": "much"}}
    await app.request("POST", f"{path}/correct", wrong, 400)

    # Deleting an attribute keeps the rest of the point
    points = {"points": [target], "field": "phase"}
    assert (await app.request("POST", f"{path}/delete", points))["count"] == 1
    row = (await influx.rows(entity))[1]
    assert (row["value"], row["power"], "phase_str" in row) == (1.5, 7, False)
    part = {"from": mark["mark_from"], "to": mark["mark_to"], "field": "power"}
    assert (await app.request("POST", f"{path}/delete", part))["count"] == 3
    rows = await influx.rows(entity)
    assert [r["value"] for r in rows] == [0, 1.5, 2, 3, 4, 5, 99]
    assert [r.get("power") for r in rows] == [0, None, None, None, 40, 50, None]
    assert rows[2]["phase_str"] == "L2"

    for _ in range(3):
        entry = (await view())["journal"][0]["id"]
        await app.request("POST", f"{path}/undo", {"entry": entry})
    assert await influx.rows(entity) == original


async def test_attributes_in_the_list(app, ha, influx):
    entity = "sensor.outlet"
    extra = {"unit_of_measurement": "W", "state_class": "measurement", "voltage": 230}
    await ha.state(entity, 5, current=1.5, **extra)

    async def listed(opened):
        found = {e["id"]: e for e in await app.get(f"entities?open={opened}")}
        return found[entity]

    # What every entity has does not count
    assert ((await listed(""))["extra"], (await listed(""))["attributes"]) == (2, [])
    for opened in ("all", entity):
        names = [a["name"] for a in (await listed(opened))["attributes"]]
        assert names == ["current", "voltage"]
    await app.rules(entity, decimals=1)
    path = f"entities/{entity}/attribute"
    await app.request("POST", path, {"name": "voltage", "on": True})
    await app.request("POST", path, {"name": "current", "on": True})
    await app.request("POST", path, {"name": "current", "on": False})
    detail = await app.get(f"entities/{entity}")
    assert detail["rules"] == {"decimals": 1, "attributes": ["voltage"]}
    assert [a["on"] for a in (await listed("all"))["attributes"]] == [False, True]
    await app.enable(entity)
    await eventually(influx, entity, [5])
    row = (await influx.rows(entity))[0]
    assert (row["voltage"], "current" in row) == (230, False)
    await app.enable(entity, False)


async def test_facts_about_the_database(app, influx, session):
    status = await app.get("status")
    assert status["written"]["today"] > 0
    facts = await app.get("database")
    assert facts["database"] == DATABASE
    assert facts["retention"] in (None, "0s")
    assert facts["measurements"] > 5 and facts["series"] >= facts["measurements"]
    assert 0 < facts["first"] <= facts["last"] <= now_ms() + 1000
    assert "size" in facts


async def test_facts_with_few_rights(influx, session):
    """A normal user sees everything, the size as well."""
    name = "facts_test"
    await influx.query(f'CREATE DATABASE "{name}" WITH DURATION 30d')
    await influx.query("CREATE USER reader WITH PASSWORD 'reader'")
    await influx.query(f'GRANT ALL ON "{name}" TO reader')
    client = InfluxV1(session, Connection(INFLUX_URL, name, "reader", "reader"))
    try:
        await client.write(["a value=1", "b value=2"])
        facts = await client.facts()
        assert facts["retention"] == "720h0m0s"
        assert facts["size"] >= 0
    finally:
        await influx.query("DROP USER reader")
        await influx.query(f'DROP DATABASE "{name}"')


async def test_device_area_and_floor(app, ha):
    floor = await ha.command("config/floor_registry/create", name="Oben", level=1)
    area = await ha.command(
        "config/area_registry/create", name="Bad", floor_id=floor["floor_id"]
    )
    await ha.command(
        "config/entity_registry/update",
        entity_id="input_boolean.start",
        area_id=area["area_id"],
    )

    async def placed():
        found = {e["id"]: e for e in await app.get("entities")}["input_boolean.start"]
        return (found["area"], found["floor"], found["level"]) == ("Bad", "Oben", 1)

    await wait_for(placed)


async def test_renamed_label_switches_nothing_off(app, ha):
    await app.enable("input_boolean.start")
    labels = await ha.command("config/label_registry/list")
    label = next(x["label_id"] for x in labels if x["name"] == "Influx")

    async def is_on():
        found = {e["id"]: e for e in await app.get("entities")}
        return found["input_boolean.start"]["on"]

    async def name():
        return (await app.get("settings"))["label"]

    await ha.command("config/label_registry/update", label_id=label, name="Datenbank")
    await wait_for(lambda: _equal(name, "Datenbank"))
    assert await is_on()
    # A new name entered in the app renames the label in HA
    await app.request("PUT", "settings/label", {"label": "Influx"})
    labels = await ha.command("config/label_registry/list")
    assert {x["label_id"]: x["name"] for x in labels}[label] == "Influx"
    assert await is_on()


async def _equal(get, expected):
    return await get() == expected


async def test_history_of_home_assistant_is_taken_over(app, ha, influx):
    entity = "sensor.late"
    for state in (1, 2, "unavailable", 3):
        await ha.state(entity, state)
    # The recorder commits every 5 seconds
    await asyncio.sleep(7)
    await app.enable(entity)
    await eventually(influx, entity, [3])
    path = f"entities/{entity}/history"
    assert (await app.get(path))["count"] == 3
    assert await influx.values(entity) == [3]
    assert (await app.request("POST", path, {}))["count"] == 3
    assert await influx.values(entity) == [1, 2, 3, 3]
    assert (await app.get(path))["count"] == 0
    # The time while it was switched off, and nothing before
    await app.enable(entity, False)
    await ha.state(entity, 4)
    await ha.state(entity, 5)
    await asyncio.sleep(7)
    await app.enable(entity)
    await eventually(influx, entity, [1, 2, 3, 3, 5])
    assert (await app.request("POST", path, {}))["count"] == 2
    assert await influx.values(entity) == [1, 2, 3, 3, 4, 5, 5]


async def test_gap_with_another_writer(app, ha, influx):
    for entity in ("sensor.own", "sensor.shared"):
        await ha.state(entity, 1)
        await app.enable(entity)
    await eventually(influx, "sensor.own", [1])
    await app.stop()
    await ha.state("sensor.own", 2)
    # Older than the minute that is always read again
    await asyncio.sleep(65)
    await ha.state("sensor.own", 3)
    await influx.write("sensor.shared,domain=sensor,entity_id=shared value=9")
    await app.start()
    await eventually(influx, "sensor.own", [1, 2, 3], timeout=40)


async def test_same_format_as_home_assistant(app, ha, influx, session):
    """HA's own integration writes the same states into another database."""
    database = "influx_logger_ha"
    await influx.query(f'DROP DATABASE "{database}"')
    await influx.query(f'CREATE DATABASE "{database}"')

    async def flow(path, data):
        async with session.post(
            f"{HA_URL}/api/config/config_entries/flow{path}",
            json=data,
            headers={"Authorization": f"Bearer {ha.token}"},
        ) as response:
            return await response.json()

    step = await flow("", {"handler": "influxdb"})
    path = "/" + step["flow_id"]
    await flow(path, {"next_step_id": "configure_v1"})
    access = app.access(url=INFLUX_URL, database=database) | {"verify_ssl": False}
    assert (await flow(path, access))["type"] == "create_entry"

    attributes = {
        "friendly_name": "Test, Küche",
        "unit_of_measurement": "W",
        "voltage": "231 V",
        "since": "2026-12-30T16:00:00+00:00",
        "active": True,
        "list": [1, 2],
        "value": 7,
        "changed_by": 4711,
    }
    cases = {
        "sensor.same": ("5", "6.5"),
        "binary_sensor.same": ("on", "off"),
        "lock.same": ("locked", "unlocked"),
        "cover.same": ("closed", "open"),
        "person.same": ("home", "not_home"),
        "sensor.same_text": ("tilted", "wide"),
    }
    for entity, states in cases.items():
        await ha.state(entity, states[0], **attributes)
        await app.rules(entity, attributes="all")
        await app.enable(entity)
    for entity, states in cases.items():
        for state in (states[1], states[0], states[1]):
            await ha.state(entity, state, **attributes)

    async def stored(name, entity):
        found = {}
        for series in await influx.query(f'SELECT * FROM "{entity}" GROUP BY *', name):
            tags = tuple(sorted(series["tags"].items()))
            for row in series["values"]:
                fields = dict(zip(series["columns"], row, strict=True))
                if fields.get("logger_repeated"):
                    continue  # the step before a change, only the app has it
                found[fields.pop("time"), tags] = {
                    k: v
                    for k, v in fields.items()
                    if v is not None and not k.startswith("logger_")
                }
        return found

    for entity in cases:

        async def complete(entity=entity):
            both = [await stored(name, entity) for name in (DATABASE, database)]
            return both if min(map(len, both)) >= 4 else None

        own, theirs = await wait_for(complete)
        # The first point differs, the app writes it when it is switched on
        same = sorted(theirs)[-3:]
        assert sorted(own)[-3:] == same
        if entity == "sensor.same_text":
            # Like HA: the attribute "value" is stored under its name
            assert {own[key]["value"] for key in same} == {7}
        assert [own[key] for key in same] == [theirs[key] for key in same]
        # HA can go on writing into the database of the app
        await influx.query(
            f'SELECT * INTO "{DATABASE}"."autogen"."{entity}"'
            f' FROM "{database}"."autogen"."{entity}" GROUP BY *'
        )


async def test_status_sensor(ha):
    async def published():
        states = await ha.command("get_states")
        return next(
            (s for s in states if s["entity_id"] == "sensor.influx_logger_last_write"),
            None,
        )

    state = await wait_for(published, what="status sensor")
    assert state["attributes"]["device_class"] == "timestamp"


async def test_missing_database_keeps_values(app, ha, influx):
    await influx.query(f'DROP DATABASE "{DATABASE}"')
    await ha.state("sensor.healthy", 50)

    async def reported():
        status = await app.get("status")
        return "fehlt" in status["influx"]["error"] and status["buffer"]["memory"]

    await wait_for(reported)
    await influx.query(f'CREATE DATABASE "{DATABASE}"')
    await eventually(influx, "sensor.healthy", [50], timeout=40)
