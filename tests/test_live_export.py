"""Values of InfluxDB in the long-term statistics of Home Assistant."""

import asyncio
from datetime import UTC, datetime
from itertools import pairwise

from conftest import wait_for
import pytest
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

ENERGY = {
    "unit_of_measurement": "kWh",
    "device_class": "energy",
    "state_class": "total_increasing",
}
# Home Assistant has the last two days, InfluxDB much more
FIRST = NOW - 2 * DAY * SECOND


def iso(ts):
    return datetime.fromtimestamp(ts / SECOND, UTC).isoformat()


async def recorded(ha, entity_id, stats, unit, unit_class, counter):
    """What Home Assistant has calculated itself."""
    meta = {
        "has_sum": counter, "mean_type": 0 if counter else 1, "name": None,
        "source": "recorder", "statistic_id": entity_id, "unit_class": unit_class,
        "unit_of_measurement": unit,
    }  # fmt: skip
    await ha.command("recorder/import_statistics", metadata=meta, stats=stats)

    async def there():
        return len(await stored(ha, entity_id, unit, unit_class)) >= len(stats)

    await wait_for(there)


async def stored(ha, entity_id, unit="kWh", unit_class="energy", period="hour"):
    found = await ha.command(
        "recorder/statistics_during_period",
        start_time=iso(0),
        statistic_ids=[entity_id],
        period=period,
        units={unit_class: unit},
    )
    return found.get(entity_id, [])


async def meter(app, ha, influx, name, reading, days=20, **attributes):
    """A counter with one reading per half hour. reading: of hours since the start."""
    entity_id = await sensor(app, ha, name, 5000, **(ENERGY | attributes))
    start = NOW - days * DAY * SECOND
    # A reading at the full hour would belong to the hour before
    begin = start + 60 * SECOND
    await write(
        influx,
        [
            f"{tags(entity_id)} value={float(reading(i / 2))} {begin + i * HOUR // 2}"
            for i in range(days * 48)
        ],
    )
    begin = (FIRST - start) // HOUR
    stats = [
        {
            "start": iso(FIRST + h * HOUR),
            "state": float(reading(begin + h + 0.5)),
            # Home Assistant begins with the first reading it has seen
            "sum": float(reading(begin + h + 0.5) - reading(begin)),
        }
        for h in range(40)
    ]
    await recorded(ha, entity_id, stats, "kWh", "energy", True)
    # The present value is on its way
    await asyncio.sleep(1.5)
    return entity_id


def each(found):
    """Consumption per hour."""
    sums = [x["sum"] for x in found]
    return [b - a for a, b in pairwise(sums)]


def text(plan, part):
    return next(x for x in plan["checks"] if part in x["text"])


async def test_counter(app, ha, influx):
    entity_id = await meter(app, ha, influx, "export_counter", lambda h: 1000 + h)
    old = await stored(ha, entity_id)
    points = await rows(influx, entity_id)

    plan = await preview(app, "export", entity=entity_id)
    assert plan["count"] == 18 * 24 and plan["counter"] and plan["fits"]
    assert text(plan, "Vergleich")["ok"] is True
    assert "1 kWh" in text(plan, "Größter Zuwachs")["detail"]
    assert sum(x["count"] for x in plan["sums"]) == pytest.approx(18 * 24 - 1)
    # Both curves meet
    new, there = (x["points"] for x in plan["charts"])
    assert new[-1] == there[0]
    assert await stored(ha, entity_id) == old

    done = await job(app, "export", entity=entity_id, backup=True)
    assert "432 Stunden ab" in done["text"] and done["unit"] == "Stunden"
    found = await stored(ha, entity_id)
    assert len(found) == 18 * 24 + 40
    assert found[0]["sum"] == pytest.approx(0) and found[0]["state"] == 1000.5
    assert each(found) == pytest.approx([1] * (len(found) - 1))
    # What Home Assistant had stays as it is, only all sums are higher
    assert [x["state"] for x in found[-40:]] == [x["state"] for x in old]
    assert each(found[-40:]) == pytest.approx(each(old))
    assert await rows(influx, entity_id) == points
    again = await preview(app, "export", entity=entity_id)
    assert again["count"] == 0
    assert (
        "keine älteren"
        in ((await job(app, "export", entity=entity_id, backup=True))["text"])
    )

    entry = next(e for e in await app.get("journal") if e["id"] == done["entry"])
    assert (entry["action"], entry["count"]) == ("export", 432)
    await job(app, "undo", id=done["entry"])
    assert await stored(ha, entity_id) == old
    assert await rows(influx, entity_id) == points


async def test_counter_with_all_problems(app, ha, influx):
    """Replaced, away for a moment, one impossible value."""

    def reading(h):
        if h in (100, 100.5, 101):
            return 0
        if h == 200.5:
            return 888_888
        return 7000 + h if h < 300 else 2000 + (h - 300)

    entity_id = await meter(app, ha, influx, "export_problems", reading)
    plan = await preview(app, "export", entity=entity_id)
    assert plan["fits"]
    assert "7299,5 → 2000,5" in text(plan, "beginnt neu")["detail"]
    assert "888888" in text(plan, "Falsche Werte")["detail"]
    await job(app, "export", entity=entity_id, backup=True)
    found = await stored(ha, entity_id)
    growth = each(found)
    assert min(growth) >= 0 and max(growth) <= 3.1
    # Only the hour of the replacement is unknown
    assert found[-1]["sum"] == pytest.approx(len(found) - 1, abs=1.1)


async def test_meter_per_day(app, ha, influx):
    entity_id = await meter(
        app, ha, influx, "export_daily", lambda h: (h % 24) * 0.5, days=12
    )
    plan = await preview(app, "export", entity=entity_id)
    assert "regelmäßig" not in str(plan["checks"])
    assert not any("Falsche" in x["text"] for x in plan["checks"])
    await job(app, "export", entity=entity_id, backup=True)
    days = (await stored(ha, entity_id))[: 10 * 24]
    assert days[-1]["sum"] == pytest.approx(10 * 24 * 0.5, abs=3)


async def test_largest_growth(app, ha, influx):
    """A second meter with a higher reading, only the user can know that."""
    entity_id = await meter(
        app, ha, influx, "export_limit", lambda h: 100 + h if h < 200 else 9000 + h
    )
    plan = await preview(app, "export", entity=entity_id)
    assert text(plan, "Größter Zuwachs")["ok"] is None
    assert plan["limit_hint"] == 3
    plan = await preview(app, "export", entity=entity_id, limit=plan["limit_hint"])
    assert text(plan, "nicht gezählt") and plan["limit_hint"] is None
    assert sum(x["count"] for x in plan["sums"]) < 18 * 24
    assert (
        "über 0"
        in ((await preview(app, "export", 400, entity=entity_id, limit=-1))["error"])
    )


async def test_two_times_and_undo(app, ha, influx):
    """First one year, later everything. The newer one has to be undone first."""
    entity_id = await meter(app, ha, influx, "export_twice", lambda h: 10 + h, days=30)
    old = await stored(ha, entity_id)
    first = await job(app, "export", entity=entity_id, backup=True, days=10)
    between = await stored(ha, entity_id)
    assert 8 * 24 - 2 <= len(between) - len(old) <= 8 * 24
    second = await job(app, "export", entity=entity_id, backup=True)
    found = await stored(ha, entity_id)
    assert each(found) == pytest.approx([1] * (len(found) - 1))
    refused = await job(app, "undo", fails=True, id=first["entry"])
    assert "zuerst den neueren" in refused["error"]
    await job(app, "undo", id=second["entry"])
    assert await stored(ha, entity_id) == between
    await job(app, "undo", id=first["entry"])
    assert await stored(ha, entity_id) == old


async def test_measured_values(app, ha, influx):
    """In W instead of kW, with hours in which nothing has changed."""
    entity_id = await sensor(app, ha, "export_power", 700)
    start = NOW - 10 * DAY * SECOND
    lines = []
    for h in range(10 * 24 - 2):
        if h % 4 == 3 or 50 <= h < 60:
            continue
        ts = start + h * HOUR
        # Three quarters of the hour with the first value
        lines.append(f"{tags(entity_id)} value={1000.0 + h} {ts}")
        lines.append(f"{tags(entity_id)} value={2000.0 + h} {ts + HOUR * 3 // 4}")
    await write(influx, lines)
    stats = []
    for h in range(8 * 24, 9 * 24):
        mean = 2000 + h - 1 if h % 4 == 3 else 1250 + h
        stats.append(
            {
                "start": iso(start + h * HOUR), "mean": mean / 1000,
                "min": mean / 1000, "max": mean / 1000,
            }
        )  # fmt: skip
    await recorded(ha, entity_id, stats, "kW", "power", False)
    old = await stored(ha, entity_id, "kW", "power")
    plan = await preview(app, "export", entity=entity_id)
    assert plan["fits"] and not plan["counter"] and plan["sums"] == []
    assert text(plan, "Umgerechnet")["detail"] == "Faktor 0,001"
    done = await job(app, "export", entity=entity_id, backup=True)
    found = {
        int(x["start"]) * 1_000_000: x for x in await stored(ha, entity_id, "kW", "power")
    }
    assert found[start]["mean"] == pytest.approx(1.25)
    assert (found[start]["min"], found[start]["max"]) == (1, 2)
    carried = found[start + 3 * HOUR]
    assert carried["mean"] == carried["min"] == carried["max"] == pytest.approx(2.002)
    # Nobody knows what happened in a long pause
    assert start + 55 * HOUR not in found
    assert len(found) == plan["count"] + 24
    await job(app, "undo", id=done["entry"])
    assert await stored(ha, entity_id, "kW", "power") == old


async def test_refused(app, ha, influx):
    await ha.state("sensor.export_plain", 5)
    answer = await preview(app, "export", 400, entity="sensor.export_plain")
    assert "keine Langzeitstatistik" in answer["error"]

    entity_id = await sensor(app, ha, "export_none")
    answer = await preview(app, "export", 400, entity=entity_id)
    assert "noch keine Stunde" in answer["error"]

    # Something else than in Home Assistant
    start = NOW - 10 * DAY * SECOND
    await write(
        influx,
        [f"{tags(entity_id)} value={500 + i % 7} {start + i * HOUR}" for i in range(230)],
    )
    stats = [
        {"start": iso(FIRST + h * HOUR), "mean": 90, "min": 80, "max": 95}
        for h in range(30)
    ]
    await recorded(ha, entity_id, stats, "W", "power", False)
    plan = await preview(app, "export", entity=entity_id)
    assert not plan["fits"] and text(plan, "Vergleich")["ok"] is False
    failed = await job(app, "export", fails=True, entity=entity_id, backup=True)
    assert "passen nicht" in failed["error"]
    assert len(await stored(ha, entity_id, "W", "power")) == 30


async def test_backup_is_needed(app, ha, influx):
    entity_id = await meter(app, ha, influx, "export_backup", lambda h: 1 + h, days=5)
    plan = await preview(app, "export", entity=entity_id)
    if plan["backup"]["fresh"]:
        pytest.skip("this Home Assistant has a backup")
    failed = await job(app, "export", fails=True, entity=entity_id)
    assert "Backup" in failed["error"]
    assert len(await stored(ha, entity_id)) == 40


async def test_cancel_puts_everything_back(app, ha, influx):
    entity_id = await meter(app, ha, influx, "export_cancel", lambda h: 1 + h, days=200)
    old = await stored(ha, entity_id)
    await app.request(
        "POST", "job", {"kind": "export", "entity": entity_id, "backup": True}
    )

    async def begun():
        found = (await app.get("job"))["job"]
        assert found["state"] == "running", found
        return found["unit"] == "Stunden" and found["done"]

    await wait_for(begun)
    await app.request("POST", "job/cancel", {})

    async def over():
        return (await app.get("job"))["job"]["state"] == "cancelled"

    await wait_for(over)
    await asyncio.sleep(0.5)
    assert await stored(ha, entity_id) == old
    assert not [e for e in await app.get("journal") if e["measurement"] == entity_id]


async def begin(app, entity_id):
    """Start a job and wait until the first hours are there."""
    order = {"kind": "export", "entity": entity_id, "backup": True}
    await app.request("POST", "job", order)

    async def under_way():
        found = (await app.get("job"))["job"]
        assert found["state"] == "running", found
        return found["unit"] == "Stunden" and found["done"]

    await wait_for(under_way)


async def test_home_assistant_is_away(app, ha, influx):
    """The job waits and nothing is counted twice."""
    entity_id = await meter(app, ha, influx, "export_away", lambda h: 1 + h, days=300)
    await begin(app, entity_id)
    await app.ha.unplug()
    await asyncio.sleep(3)
    found = (await app.get("job"))["job"]
    assert (found["state"], found["waits"]) == ("running", "Home Assistant")
    await app.ha.plug()

    async def over():
        found = (await app.get("job"))["job"]
        return found if found["state"] != "running" else None

    assert (await wait_for(over, 60))["state"] == "done"
    found = await stored(ha, entity_id)
    assert len(found) == 298 * 24 + 40 and found[0]["sum"] == pytest.approx(0)
    assert each(found) == pytest.approx([1] * (len(found) - 1))


async def test_killed_in_the_middle(app, ha, influx):
    entity_id = await meter(app, ha, influx, "export_killed", lambda h: 1 + h, days=300)
    old = await stored(ha, entity_id)
    await begin(app, entity_id)
    await app.stop(kill=True)
    assert len(await stored(ha, entity_id)) > len(old)
    await app.start()

    async def ready():
        status = await app.get("status")
        return status["influx"]["connected"] and status["ha"]["connected"]

    await wait_for(ready)
    entry = next(e for e in await app.get("journal") if e["measurement"] == entity_id)
    assert entry["state"] == "interrupted"
    await job(app, "undo", id=entry["id"])
    assert await stored(ha, entity_id) == old
