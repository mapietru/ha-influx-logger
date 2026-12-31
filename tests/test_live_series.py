"""Whole series: long charts, equal values, numbers for texts, comparison."""

import asyncio
import itertools
import math

from influx_logger.influx_v1 import Connection, InfluxV1
from influx_logger.overview import Overview
import pytest
from test_live_care import (  # noqa: F401
    DATABASE,
    DAY,
    INFLUX_URL,
    NOW,
    OTHER,
    SECOND,
    connected,
    job,
    preview,
    rows,
    sensor,
    tags,
    write,
)

MINUTE = 60 * SECOND


async def test_long_chart_has_every_extreme(app, influx, tmp_path):
    """The same numbers with and without remembered hours, compared with the data."""
    name = "sensor.series_long"
    start = NOW - 400 * DAY * SECOND + 1234 * SECOND
    data = {start + i * 5 * MINUTE + i % 7: float(i % 311) for i in range(100_000)}
    peak, dip = sorted(data)[30_000], sorted(data)[70_001]
    data[peak], data[dip] = 90_000.5, -777.25
    await write(influx, [f"{name} value={x!r} {ts}" for ts, x in data.items()])
    access = Connection(INFLUX_URL, DATABASE, "admin", "admin")
    plain = InfluxV1(influx.session, access)
    cache = Overview(tmp_path)
    fast = InfluxV1(influx.session, access, cache)
    first, last = min(data), max(data)
    spans = [
        (0, NOW),
        (first + 1, last - 1),
        (first + 40 * DAY * SECOND + 77, first + 200 * DAY * SECOND + 5),
        (first + 40 * DAY * SECOND, first + 43 * DAY * SECOND),
    ]
    for begin, end in spans:
        wanted = {ts: x for ts, x in data.items() if begin <= ts <= end}
        for client in (plain, fast, fast):
            found = await client.summary(name, ["value"], begin, end)
            assert found["count"] == len(wanted)
            assert (found["first"]["t"], found["last"]["t"]) == (
                min(wanted),
                max(wanted),
            )
            low, high = min(wanted.values()), max(wanted.values())
            assert (found["min"], found["max"]) == (low, high)
            assert (wanted[found["min_at"]], wanted[found["max_at"]]) == (low, high)
            numbers = [value for _, value in found["chart"]]
            assert (min(numbers), max(numbers)) == (low, high)
            times = [ts for ts, _ in found["chart"]]
            assert times == sorted(times) and 300 < len(times) <= 2100
            assert times[0] >= begin and times[-1] <= end
    assert list(tmp_path.iterdir())
    # A change through the same client is visible at once
    await fast.delete_points(name, [(peak, {})])
    cache.settle()
    assert (await fast.summary(name, ["value"], 0, NOW))["max"] == 310


async def test_chart_in_the_app_follows_a_job(app, ha, influx):
    entity_id = await sensor(app, ha, "series_change")
    start = NOW - 300 * DAY * SECOND
    lines = [
        f"{tags(entity_id)} value={i % 100 + 1} {start + i * MINUTE}"
        for i in range(150_000)
    ]
    spike = start + 77_777 * MINUTE
    lines.append(f"{tags(entity_id)} value=5000000 {spike}")
    await write(influx, lines)
    path = f"entities/{entity_id}/values?from=0&to=1&all=1"
    for _ in range(2):
        summary = (await app.get(path))["summary"]
        assert (summary["max"], summary["max_at"]) == (5_000_000, str(spike))
    at = spike // 1_000_000
    body = {"from": at, "to": at}
    await app.request("POST", f"entities/{entity_id}/delete", body)
    summary = (await app.get(path))["summary"]
    assert (summary["min"], summary["max"]) == (1, 100)
    entry = (await app.get("journal"))[0]
    await app.request("POST", f"entities/{entity_id}/undo", {"entry": entry["id"]})
    assert (await app.get(path))["summary"]["max"] == 5_000_000
    everything = {"entity": entity_id, "from": 0, "to": NOW // 1_000_000}
    await job(app, "change", **everything, action="scale", factor=2, offset=1)
    summary = (await app.get(path))["summary"]
    assert (summary["min"], summary["max"]) == (3, 10_000_001)
    (entry,) = [e for e in await app.get("journal") if e["action"] == "change"][:1]
    # Portions without a pause between them are one range
    assert entry["ranges"] == 1
    await job(app, "undo", id=entry["id"])
    assert (await app.get(path))["summary"]["max"] == 5_000_000


async def test_equal_values_are_removed(app, ha, influx):
    entity_id = await sensor(app, ha, "series_equal")
    start = NOW - 40 * DAY * SECOND
    # A new value every two hours, stored every minute, an outage on the 10th day
    lines = [
        f"{tags(entity_id)} value={i // 120 % 5} {start + i * MINUTE}"
        for i in range(30 * 1440)
        if not 14_400 <= i < 15_840
    ]
    await write(influx, lines)
    await asyncio.sleep(1.5)
    before = await rows(influx, entity_id)
    request = {"entity": entity_id, "days": 5, "method": "equal", "seconds": 1800}
    plan = await preview(app, "condense", **request)
    assert plan["estimated"] and plan["before"] == 29 * 1440
    # Both ends of each two hours and three values in between
    assert plan["after"] == pytest.approx(29 * 12 * 5, rel=0.05)
    assert await rows(influx, entity_id) == before
    await job(app, "condense", **request)
    after = await rows(influx, entity_id)
    old = [r for r in after if r[0] < NOW - 5 * DAY * SECOND]
    assert len(old) == pytest.approx(29 * 12 * 5, abs=8)
    assert all(row in before for row in after)
    values = dict((ts, dict(fields)["value"]) for ts, _, fields in old)
    times = sorted(values)
    pause = [b - a for a, b in itertools.pairwise(times) if b - a > 30 * MINUTE]
    assert pause == [1441 * MINUTE]
    # The curve is the same at every moment
    original = {ts: dict(f)["value"] for ts, _, f in before if ts <= times[-1]}
    current = None
    for ts in sorted(original):
        current = values.get(ts, current)
        assert current == original[ts]
    entry = next(e for e in await app.get("journal") if e["action"] == "condense")
    assert "Abstand 30 min" in entry["note"]
    await job(app, "undo", id=entry["id"])
    assert await rows(influx, entity_id) == before


async def test_equal_states_every_night(app, ha, influx):
    entity_id = "sensor.series_state"
    await ha.state(entity_id, "Automatik")
    await app.enable(entity_id)
    start = NOW - 10 * DAY * SECOND
    texts = ("Automatik", "Hand")
    lines = [
        f'{tags(entity_id)} state="{texts[i // 60 % 2]}" {start + i * MINUTE}'
        for i in range(6 * 1440)
    ]
    await write(influx, lines)
    request = {"entity": entity_id, "days": 5, "method": "equal", "seconds": 86_400}
    plan = await preview(app, "condense", **request)
    assert plan["before"] == 5 * 1440
    await job(app, "condense", **request, rule=True)
    old = [r for r in await rows(influx, entity_id) if r[0] < NOW - 5 * DAY * SECOND]
    assert len(old) <= 5 * 48 + 2
    rule = next(r for r in await app.get("condense") if r["id"] == entity_id)
    assert (rule["method"], rule["seconds"]) == ("equal", 86_400)
    assert "nichts" in (await job(app, "rules"))["text"]
    await app.request("POST", "condense/stop", {"id": entity_id})
    # Other lengths belong to the other method
    await preview(app, "condense", 400, **request | {"seconds": 900})
    await preview(app, "condense", 400, **request | {"method": "mean"})


async def test_series_without_equal_values_stays(app, ha, influx):
    entity_id = await sensor(app, ha, "series_different")
    start = NOW - 20 * DAY * SECOND
    lines = [f"{tags(entity_id)} value={i} {start + i * MINUTE}" for i in range(20_000)]
    await write(influx, lines)
    request = {"entity": entity_id, "days": 2, "method": "equal", "seconds": 600}
    plan = await preview(app, "condense", **request)
    assert plan["before"] == plan["after"] == 20_000
    assert "nichts" in (await job(app, "condense", **request))["text"]


@pytest.mark.parametrize("seconds", [15, 30])
async def test_condense_to_seconds(app, ha, influx, seconds):
    entity_id = await sensor(app, ha, f"series_power_{seconds}")
    start = NOW - 3 * DAY * SECOND
    lines = [
        f"{tags(entity_id)} value={i % seconds} {start + i * SECOND}" for i in range(7200)
    ]
    await write(influx, lines)
    request = {"entity": entity_id, "days": 1, "seconds": seconds}
    assert (await preview(app, "condense", **request))["after"] == 7200 // seconds
    await job(app, "condense", **request)
    old = [r for r in await rows(influx, entity_id) if r[0] < NOW - DAY * SECOND]
    assert [ts for ts, _, _ in old] == [
        start + i * seconds * SECOND for i in range(7200 // seconds)
    ]
    assert dict(old[0][2]) == {
        "value": (seconds - 1) / 2,
        "logger_min": 0,
        "logger_max": seconds - 1,
    }
    entry = next(e for e in await app.get("journal") if e["action"] == "condense")
    assert entry["note"] == f"auf {seconds} s"


async def test_numbers_for_a_whole_series(app, ha, influx):
    entity_id = "sensor.series_texts"
    await ha.state(entity_id, "Aus")
    await app.enable(entity_id)
    start = NOW - 30 * DAY * SECOND
    texts = ("Aus", "Eco", "Party", "Abtauen")
    lines = [
        f'{tags(entity_id)} state="{texts[i % 4]}",power={i} {start + i * MINUTE}'
        for i in range(25_000)
    ]
    await write(influx, lines)
    await asyncio.sleep(1.5)
    before = await rows(influx, entity_id)
    found = await preview(app, "map", entity=entity_id)
    # Read from the database, a known word has a number already
    assert {x["text"]: x["number"] for x in found["texts"]} == {
        "Aus": 0, "Eco": None, "Party": None, "Abtauen": None,
    }  # fmt: skip
    assert found["count"] == 6250
    assert (await app.get(f"entities/{entity_id}"))["numbers"] == {"Aus": 0}
    numbers = {"Aus": 0, "Eco": 1, "Party": 2.5, "Abtauen": None}
    found = await preview(app, "map", entity=entity_id, numbers=numbers)
    assert found["count"] == 18_750
    done = await job(app, "map", entity=entity_id, numbers=numbers)
    assert done["text"] == "18.750 Werte mit neuer Zahl."
    after = await rows(influx, entity_id)
    assert len(after) == len(before)
    for ts, _, fields in after:
        point = dict(fields)
        if ts < NOW - DAY * SECOND:
            assert point.get("value") == numbers[point["state"]]
            assert point["power"] == (ts - start) // MINUTE
    # New values get the same numbers
    await ha.state(entity_id, "Party")
    await asyncio.sleep(1.5)
    assert dict((await rows(influx, entity_id))[-1][2])["value"] == 2.5
    assert (await preview(app, "map", entity=entity_id))["count"] == 0
    assert "passen" in (await job(app, "map", entity=entity_id))["text"]
    entry = next(e for e in await app.get("journal") if e["action"] == "map")
    await job(app, "undo", id=entry["id"])
    left = await rows(influx, entity_id)
    assert [r for r in left if r[0] < NOW - DAY * SECOND] == [
        r for r in before if r[0] < NOW - DAY * SECOND
    ]
    error = await preview(app, "map", 400, entity="sensor.series_equal")
    assert "keine Texte" in error["error"]


async def test_dates_as_unix_time(app, ha, influx):
    entity_id = "sensor.series_date"
    text = "2026-12-31T17:00:00+00:00"
    await ha.state(entity_id, text, device_class="timestamp")
    await app.enable(entity_id)
    old = NOW - DAY * SECOND
    lines = [
        f'{tags(entity_id)} state="2025-01-0{i}T00:00:00+00:00" {old + i}'
        for i in range(1, 6)
    ]
    await write(influx, [*lines, f'{tags(entity_id)} state="idle" {old}'])
    assert (await app.get(f"entities/{entity_id}"))["date"]
    await app.rules(entity_id, store="time")
    await asyncio.sleep(1.5)
    found = dict((await rows(influx, entity_id))[-1][2])
    assert found == {"state": text, "value": 1798736400000.0}
    # Also for what is stored already
    plan = await preview(app, "map", entity=entity_id)
    assert plan["dates"] and plan["count"] >= 5
    await job(app, "map", entity=entity_id)
    found = {
        dict(f)["state"]: dict(f).get("value")
        for _, _, f in await rows(influx, entity_id)
    }
    assert found["2025-01-02T00:00:00+00:00"] == 1735776000000
    assert found["idle"] is None
    assert (await preview(app, "map", entity=entity_id))["count"] == 0
    assert (await app.get(f"entities/{entity_id}/numbers"))["count"] == 0


async def test_compare(app, ha, influx):
    entity_id = await sensor(app, ha, "series_ours")
    other = await sensor(app, ha, "series_theirs")
    start = NOW - 5 * DAY * SECOND
    curve = [round(60 + 50 * math.sin(i / 200)) for i in range(5 * 1440 - 10)]
    # The other one is in kW and sends every third minute only
    await write(
        influx,
        [f"{tags(entity_id)} value={x} {start + i * MINUTE}" for i, x in enumerate(curve)]
        + [
            f"{tags(other)} value={x / 1000!r} {start + i * MINUTE}"
            for i, x in enumerate(curve)
            if i % 3 == 0
        ],
    )
    span = {"from": start // 1_000_000, "to": (NOW - DAY * SECOND) // 1_000_000}
    request = {"entity": entity_id, **span}
    found = await app.request("POST", "compare", {**request, "other": other})
    assert found["count"] >= 400
    assert found["fit"]["factor"] == pytest.approx(1000, rel=0.02)
    assert abs(found["mean"] - 60) < 5
    assert [bool(c["points"]) for c in found["charts"]] == [True, True]
    assert len(found["difference"]) == found["count"]
    # A single wrong value is the largest deviation
    at = start + 2 * DAY * SECOND
    copy = "series.copy"
    await write(
        influx,
        [f"{copy} value={x} {start + i * MINUTE}" for i, x in enumerate(curve)]
        + [f"{copy} value=1000000 {at + 30 * SECOND}"],
        OTHER,
    )
    source = {"measurement": copy, "connection": {"database": OTHER}}
    found = await app.request("POST", "compare", {**request, **source})
    assert found["fit"] is None
    assert abs(found["worst_at"] * 1_000_000 - at) <= found["slot"] * SECOND
    assert found["worst"] < -10_000
    await write(influx, [f'series.words state="an" {start}'])
    for wrong in ({}, {"measurement": "gibt.es_nicht"}, {"measurement": "series.words"}):
        answer = await app.request("POST", "compare", {**request, **wrong}, 400)
        assert answer["error"]


async def test_protected_measurement(app, influx):
    name = "prognose_fremd"
    await write(influx, [f"{name} value=1 {NOW}"])
    find = lambda found: next(m for m in found if m["name"] == name)  # noqa: E731
    assert find(await app.get("measurements"))["keep"] is False
    await app.request("POST", "measurements/keep", {"name": name, "on": True})
    assert find(await app.get("measurements"))["keep"] is True
    assert "Behalten" in (await preview(app, "drop", 400, names=[name]))["error"]
    await job(app, "drop", fails=True, names=[name], backup=True, stop=True)
    assert await influx.rows(name)
    await app.request("POST", "measurements/keep", {"name": name, "on": False})
    await job(app, "drop", names=[name], backup=True, stop=True)
    assert not await influx.rows(name)
