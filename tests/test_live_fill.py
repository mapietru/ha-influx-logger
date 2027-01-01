"""Missing attributes in stored points, and the movable chart when condensing."""

import asyncio
import time

from conftest import wait_for
import pytest
from test_live_care import (
    DAY,
    HOUR,
    NOW,
    OTHER,
    SECOND,
    connected,  # noqa: F401
    job,
    preview,
    rows,
    sensor,
    tags,
    write,
)


async def record(app, entity_id, *names):
    for name in names:
        await app.request(
            "POST", f"entities/{entity_id}/attribute", {"name": name, "on": True}
        )


async def test_attributes_from_the_ha_history(app, ha, influx):
    """Recorded first without, then with attributes: the old points get them."""
    entity_id = await sensor(app, ha, "fill_history", 1, level=10, phase="a")
    for value, level, phase in ((2, 20, "a"), (3, 30, "b"), (4, 40, "b")):
        await ha.state(
            entity_id, value, level=level, phase=phase,
            unit_of_measurement="W", state_class="measurement",
        )  # fmt: skip
        await asyncio.sleep(0.3)

    async def stored():
        found = await rows(influx, entity_id)
        return found if dict(found[-1][2]).get("value") == 4 else None

    before = await wait_for(stored)
    assert not any("level" in dict(fields) for _, _, fields in before)
    request = {"entity": entity_id, "source": "history", "mode": "fields"}
    # Without a chosen attribute there is nothing to do
    assert "einschalten" in (await preview(app, "import", 400, **request))["error"]
    await record(app, entity_id, "level", "phase")

    # What happened since the last entry of the history is unknown, and stays empty
    await job(app, "import", **request)
    for _, _, fields in await rows(influx, entity_id):
        fields = dict(fields)
        assert fields.get("level") in (None, fields["value"] * 10)
    entry = (await app.get("journal"))[0]
    if entry["measurement"] == entity_id:
        await job(app, "undo", id=entry["id"])
    # Home Assistant writes its history every 5 seconds
    await asyncio.sleep(7)
    plan = await preview(app, "import", **request)
    assert plan["count"] >= 4
    assert {f["name"] for f in plan["fields"]} == {"level", "phase_str"}
    assert {f["attribute"] for f in plan["fields"]} == {"level", "phase"}
    assert plan["field"] == "level" and plan["charts"]
    before = await rows(influx, entity_id)
    done = await job(app, "import", **request)
    after = await rows(influx, entity_id)
    assert [x[:2] for x in after] == [x[:2] for x in before]
    for _, _, fields in after:
        fields = dict(fields)
        if fields["value"] in (1, 2, 3, 4):
            assert fields["level"] == fields["value"] * 10, after
            assert fields["phase_str"] == ("a" if fields["value"] < 3 else "b")
    assert "nichts gefehlt" in (await job(app, "import", **request))["text"]
    entry = next(e for e in await app.get("journal") if e["id"] == done["entry"])
    assert (entry["action"], entry["note"]) == ("fill", "level, phase")
    await job(app, "undo", id=done["entry"])
    assert await rows(influx, entity_id) == before


async def test_attributes_from_another_database(app, ha, influx):
    """Points every ten minutes leave no gap, the attributes come all the same."""
    entity_id = await sensor(app, ha, "fill_other", mode="eco")
    start = NOW - 5 * DAY * SECOND
    step = 600 * SECOND
    own = [f"{tags(entity_id)} value={i}i {start + i * step}" for i in range(600)]
    own = [line.replace("i ", " ", 1) for line in own]
    # Both kinds of an existing attribute stay, also one that differs
    own[300] = own[300].replace(" value=300", " value=300,level=-1")
    await write(influx, own)
    # The other one begins earlier, ends earlier and has other times
    theirs = [
        f'{tags(entity_id)} value={i},level={i},mode_str="m{i % 7}",icon_str="x"'
        f" {start - HOUR + i * HOUR}"
        for i in range(80)
    ]
    await write(influx, theirs, OTHER)
    await record(app, entity_id, "level", "mode")
    await asyncio.sleep(1.5)
    before = await rows(influx, entity_id)
    request = {
        "entity": entity_id, "source": "influx", "mode": "fields",
        "measurement": entity_id, "connection": {"database": OTHER},
    }  # fmt: skip
    # The source ends after 78 hours
    last = 78 * 6
    plan = await preview(app, "import", **request)
    assert plan["count"] == last + 1
    assert not plan["estimated"]
    done = await job(app, "import", **request)
    after = {ts: dict(fields) for ts, _, fields in await rows(influx, entity_id)}
    assert len(after) == len(before)
    for i in range(600):
        fields = after[start + i * step]
        assert fields["value"] == i
        assert "icon_str" not in fields
        if i > last:
            assert "level" not in fields
        else:
            hour = i // 6 + 1
            assert fields["level"] == (-1 if i == 300 else hour)
            assert fields["mode_str"] == f"m{hour % 7}"
    await job(app, "undo", id=done["entry"])
    assert await rows(influx, entity_id) == before


@pytest.mark.parametrize("shift", [-1000, 0, 1000])
async def test_times_differ_by_a_microsecond(app, ha, influx, shift):
    """Each point gets its own attribute, also the first and the last one."""
    entity_id = await sensor(app, ha, f"fill_shift_{shift + 1000}")
    start = NOW - DAY * SECOND
    for database, move, field in ((None, 0, "value"), (OTHER, shift, "value=0,level")):
        lines = [
            f"{tags(entity_id)} {field}={i} {start + i * SECOND + move}"
            for i in range(1, 4)
        ]
        await write(influx, lines, *([database] if database else []))
    await record(app, entity_id, "level")
    request = {
        "entity": entity_id, "source": "influx", "mode": "fields",
        "measurement": entity_id, "connection": {"database": OTHER},
    }  # fmt: skip
    await job(app, "import", **request)
    found = [dict(x[2]) for x in await rows(influx, entity_id) if x[0] < NOW]
    assert found == [{"value": i, "level": i} for i in range(1, 4)]


async def test_fill_is_undone_when_cancelled(app, ha, influx):
    entity_id = await sensor(app, ha, "fill_cancel", level=1)
    start = NOW - 20 * DAY * SECOND
    lines = [f"{tags(entity_id)} value={i} {start + i * SECOND}" for i in range(400_000)]
    await write(influx, lines)
    await write(influx, [f"{tags(entity_id)} value=1,level=5 {start}"], OTHER)
    await write(influx, [f"{tags(entity_id)} value=1,level=6 {NOW}"], OTHER)
    await record(app, entity_id, "level")
    request = {
        "entity": entity_id, "source": "influx", "mode": "fields",
        "measurement": entity_id, "connection": {"database": OTHER},
    }  # fmt: skip
    plan = await preview(app, "import", **request)
    assert plan["estimated"]
    assert 399_000 < plan["count"] < 401_000
    await app.request("POST", "job", {"kind": "import", **request})

    async def under_way():
        found = (await app.get("job"))["job"]
        assert found["state"] == "running", found
        return found if found["done"] > 10_000 else None

    running = await wait_for(under_way)
    await app.request("POST", "job/cancel", {"id": running["id"]})

    async def over():
        found = (await app.get("job"))["job"]
        return found if found["state"] != "running" else None

    assert (await wait_for(over, 60))["state"] == "cancelled"
    series = await influx.query(f'SELECT count(*) FROM "{entity_id}" WHERE time < {NOW}')
    counts = dict(zip(series[0]["columns"], series[0]["values"][0], strict=True))
    assert counts["count_value"] == 400_000
    assert not counts.get("count_level")


async def test_fill_refuses_other_sources(app, ha, influx):
    entity_id = await sensor(app, ha, "fill_refused", level=1)
    await record(app, entity_id, "level")
    for request in (
        {"source": "statistics", "mode": "fields"},
        {"source": "history", "mode": "replace"},
    ):
        await preview(app, "import", 400, entity=entity_id, **request)


async def test_chart_starts_where_something_happens(app, ha, influx):
    """Nothing at night, a peak at noon some days ago, then another part."""
    entity_id = await sensor(app, ha, "view_sun")
    start = NOW - 6 * DAY * SECOND
    peak = range(40_000, 42_000)
    lines = [
        f"{tags(entity_id)} value={i % 50 if i in peak else 0} {start + i * 5 * SECOND}"
        for i in range(60_000)
    ]
    await write(influx, lines)
    request = {"entity": entity_id, "days": 1, "seconds": 10, "method": "mean"}
    plan = await preview(app, "condense", **request)
    assert plan["to"] - plan["from"] == 600_000
    assert max(value for _, value in plan["charts"][0]["points"]) == 49
    low, high = plan["charts"][1]["band"][10][1:]
    assert low < high
    # Another part, only the chart is calculated
    begin = (start + 1000 * SECOND) // 10**6
    view = {"from": begin, "to": begin + 3_600_000}
    part = await preview(app, "condense", example=entity_id, **view, **request)
    assert "before" not in part
    assert abs(part["from"] - begin) <= 10_000
    assert part["shown"] == [720, 360]
    assert {value for _, value in part["charts"][0]["points"]} == {0}
    # It stays while other slots are tried out
    both = await preview(
        app, "condense", of=entity_id, **view, **request | {"seconds": 30}
    )
    assert both["before"] >= 60_000
    assert abs(both["from"] - begin) <= 30_000
    assert both["shown"][1] in (120, 121)
    # Far beside the values it stops near them, a huge part gets shorter
    for wish in ((0, 1000), (0, time.time_ns() // 10**6)):
        far = await preview(
            app, "condense", example=entity_id, **request,
            **dict(zip(("from", "to"), wish, strict=True)),
        )  # fmt: skip
        assert far["shown"][0] <= 100_000
        assert far["from"] >= far["first"] - 4 * DAY * 1000
    unknown = request | {"example": "sensor.gibt_es_nicht"}
    await preview(app, "condense", 400, **unknown)


async def test_chart_of_equal_values(app, ha, influx):
    """Switches have no value that varies, the newest part is shown."""
    entity_id = "binary_sensor.view_switch"
    await ha.state(entity_id, "off")
    await app.enable(entity_id)
    start = NOW - 3 * DAY * SECOND
    lines = [
        f'{tags(entity_id)} value={i // 50 % 2},state="{("off", "on")[i // 50 % 2]}"'
        f" {start + i * 60 * SECOND}"
        for i in range(2000)
    ]
    await write(influx, lines)
    plan = await preview(
        app, "condense", entity=entity_id, days=1, seconds=3600, method="equal"
    )
    assert plan["shown"][0] > plan["shown"][1] > 0
    assert "band" not in plan["charts"][1]
