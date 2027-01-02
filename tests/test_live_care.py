"""Jobs for stored values against a real Home Assistant and a real InfluxDB 1.x."""

import asyncio
import base64
from datetime import UTC, datetime
import json
import time

from conftest import DATABASE, INFLUX_URL, wait_for
from influx_logger.influx_v1 import Connection, InfluxV1
import pytest
import pytest_asyncio

SECOND = 1_000_000_000
DAY = 86_400
OTHER = "influx_logger_other"


@pytest_asyncio.fixture(scope="module", autouse=True)
async def connected(app, influx):
    if not (await app.get("status"))["configured"]:
        test = "settings/connection/test"
        await app.request("POST", test, app.access(create=True))
        await app.request("PUT", "settings/connection", app.access())
    await influx.query(f'DROP DATABASE "{OTHER}"')
    await influx.query(f'CREATE DATABASE "{OTHER}"')

    async def ready():
        return (await app.get("status"))["influx"]["connected"]

    await wait_for(ready)


async def write(influx, lines, database=DATABASE):
    for i in range(0, len(lines), 5000):
        async with influx.session.post(
            INFLUX_URL + "/write",
            params={"db": database},
            data="\n".join(lines[i : i + 5000]),
            headers=influx.headers,
        ) as response:
            assert response.status == 204, await response.text()


async def rows(influx, name, database=DATABASE):
    """All points with their tags, to compare before and after."""
    series = await influx.query(f'SELECT * FROM "{name}" GROUP BY *', database)
    found = []
    for one in series:
        tags = {k: v for k, v in one["tags"].items() if v}
        for row in one["values"]:
            fields = dict(zip(one["columns"], row, strict=True))
            time_ = fields.pop("time")
            fields = {k: v for k, v in fields.items() if v is not None}
            found.append((time_, sorted(tags.items()), sorted(fields.items())))
    return sorted(found, key=lambda x: json.dumps(x))


async def job(app, kind, fails=False, **data):
    await app.request("POST", "job", {"kind": kind, **data})

    async def over():
        found = (await app.get("job"))["job"]
        return found if found["state"] != "running" else None

    found = await wait_for(over, 60)
    if fails:
        assert found["state"] == "failed", found
    else:
        assert found["state"] == "done", found["error"]
    return found


async def preview(app, kind, status=200, **data):
    return await app.request("POST", "job/preview", {"kind": kind, **data}, status)


def tags(entity_id, name=None):
    domain, _, object_id = entity_id.partition(".")
    extra = f",friendly_name={name}" if name else ""
    return f"{entity_id},domain={domain},entity_id={object_id}{extra}"


async def sensor(app, ha, name, value=20, **attributes):
    """A recorded entity whose old values the test writes itself."""
    entity_id = f"sensor.{name}"
    attributes = {"unit_of_measurement": "W", "state_class": "measurement"} | attributes
    await ha.state(entity_id, value, **attributes)
    await app.enable(entity_id)
    return entity_id


HOUR = 3600 * SECOND
NOW = time.time_ns() // HOUR * HOUR


async def test_import_from_another_database(app, ha, influx):
    entity_id = await sensor(app, ha, "care_import")
    start = NOW - 60 * DAY * SECOND
    half = NOW - 20 * DAY * SECOND
    # Every ten minutes, in kW instead of W, 40 days before and 5 days in parallel
    old = [
        f"altes.strom value={(i % 50) / 1000 + 0.1},ack=true {start + i * HOUR // 6}"
        for i in range(45 * 24 * 6)
    ]
    await write(influx, old, OTHER)
    new = [
        f"{tags(entity_id)} value={(i % 50) + 100.0} {half + i * HOUR // 6}"
        for i in range(-(40 * 24 * 6) % 50, 20 * 24 * 6 - 6)
    ]
    # Same phase as the source: half = start + 40 days = 5760 steps, 5760 % 50 = 10
    new = [
        f"{tags(entity_id)} value={((i + 5760) % 50) + 100.0} {half + i * HOUR // 6}"
        for i in range(20 * 24 * 6 - 6)
    ]
    await write(influx, new)
    await asyncio.sleep(1.5)
    before = await rows(influx, entity_id)

    own = {"connection": {"database": OTHER}}
    found = await app.request("POST", "explore", {"connection": {}})
    assert {DATABASE, OTHER} <= set(found["databases"])
    assert (await app.request("POST", "explore", own))["measurements"] == ["altes.strom"]
    fields = await app.request("POST", "explore", own | {"measurement": "altes.strom"})
    assert fields["fields"] == ["ack", "value"]

    request = own | {
        "entity": entity_id,
        "source": "influx",
        "measurement": "altes.strom",
    }
    wrong = await preview(app, "import", **request)
    assert wrong["count"] == 40 * 24 * 6
    assert wrong["checks"][2]["ok"] is False
    assert wrong["factor_hint"] == 1000
    assert [len(chart["points"]) > 100 for chart in wrong["charts"]] == [True, True]
    request["factor"] = 1000
    good = await preview(app, "import", **request)
    assert good["checks"][2]["ok"] is True and good["factor_hint"] is None
    # A preview changes nothing
    assert await rows(influx, entity_id) == before

    done = await job(app, "import", **request)
    assert "5.760" in done["text"]
    after = await rows(influx, entity_id)
    assert len(after) == len(before) + 5760
    # What was there is still there
    assert set(map(str, before)) <= set(map(str, after))
    added = [row for row in after if any(k == "source" for k, _ in row[1])]
    assert dict(added[0][2]) == {"value": 100.0}
    assert dict(added[7][2]) == {"value": 107.0}
    entry = (await app.get("journal"))[0]
    assert (entry["action"], entry["count"]) == ("import", 5760)
    # Taken over a second time: nothing left to do
    assert (await preview(app, "import", **request))["count"] == 0
    await job(app, "import", fails=True, **request)

    # Replacing the overlap instead
    replace = request | {"mode": "replace"}
    planned = await preview(app, "import", **replace)
    assert (planned["count"], planned["replaced"]) == (45 * 24 * 6, 45 * 24 * 6)
    await job(app, "import", **replace)
    entries = await app.get("journal")
    assert len(entries) >= 2
    # The older one waits until the newer one is undone
    blocked = await job(app, "undo", fails=True, id=entry["id"])
    assert "neueren" in blocked["error"]
    await job(app, "undo", id=entries[0]["id"])
    assert await rows(influx, entity_id) == after
    await job(app, "undo", id=entry["id"])
    assert await rows(influx, entity_id) == before


async def test_import_into_gaps(app, ha, influx):
    entity_id = await sensor(app, ha, "care_gaps")
    start = NOW - 10 * DAY * SECOND
    await write(influx, [f"x value={i} {start + i * HOUR}" for i in range(200)], OTHER)
    # Target: day 2 to 3, then hours 80 to 90, a hole of 2 hours is no gap
    known = [*range(48, 72), *range(80, 90), *range(92, 100)]
    await write(influx, [f"{tags(entity_id)} value=-1 {start + i * HOUR}" for i in known])
    request = {
        "entity": entity_id, "source": "influx", "measurement": "x",
        "connection": {"database": OTHER},
    }  # fmt: skip
    # The present value is stored too, the last gap is longer than the source
    await asyncio.sleep(2)
    assert (await influx.values(entity_id))[-1] == 20
    assert (await preview(app, "import", **request))["count"] == 48
    request["mode"] = "gaps"
    assert (await preview(app, "import", **request))["count"] == 48 + 8 + 100
    await job(app, "import", **request)
    found = await rows(influx, entity_id)
    values = {(row[0] - start) // HOUR: dict(row[2])["value"] for row in found}
    assert [i for i in range(200) if values.get(i) == i] == [
        *range(48), *range(72, 80), *range(100, 200),
    ]  # fmt: skip
    assert 90 not in values and values[80] == -1


async def test_import_of_a_renamed_entity_with_attributes(app, ha, influx):
    entity_id = "binary_sensor.care_door"
    await ha.state(entity_id, "on", device_class="door", position="offen")
    await app.enable(entity_id)
    start = NOW - 5 * DAY * SECOND
    lines = [
        f'binary_sensor.alt value={i % 2}i,state="{["off", "on"][i % 2]}",'
        f'position_str="p{i}",akku={i}i {start + i * HOUR}'
        for i in range(10)
    ]
    await write(influx, lines, DATABASE)
    request = {
        "entity": entity_id,
        "source": "influx",
        "measurement": "binary_sensor.alt",
    }
    await job(app, "import", **request)
    found = [r for r in await rows(influx, entity_id) if r[0] < NOW - DAY * SECOND]
    assert [dict(r[2]) for r in found][:2] == [
        {"state": "off", "value": 0},
        {"state": "on", "value": 1},
    ]
    await job(app, "undo", id=(await app.get("journal"))[0]["id"])
    await job(app, "import", **request, attributes=True)
    found = [r for r in await rows(influx, entity_id) if r[0] < NOW - DAY * SECOND]
    assert dict(found[3][2]) == {
        "state": "on", "value": 1, "akku": 3, "position_str": "p3",
    }  # fmt: skip
    itself = {"entity": entity_id, "source": "influx", "measurement": entity_id}
    assert "dieselbe" in (await preview(app, "import", 400, **itself))["error"]


async def upload(app, content):
    name = str(time.time_ns())
    for i in range(0, len(content), 100_000):
        part = base64.b64encode(content[i : i + 100_000]).decode()
        body = {"id": name, "data": part, "first": i == 0}
        await app.request("POST", "upload", body)
    return name


async def test_import_from_csv(app, ha, influx):
    entity_id = await sensor(app, ha, "care_csv", unit_of_measurement="°C")
    base = int(datetime(2024, 1, 1, tzinfo=UTC).timestamp())
    lines = ["Datum;Fühler;Temperatur"]
    for i in range(20_000):
        moment = datetime.fromtimestamp(base + 60 * i, UTC)
        lines += [f"{moment:%d.%m.%Y %H:%M:%S};{name};{i / 10:.1f}".replace(".0;", ".0;")
                  for name in ("innen", "außen")]  # fmt: skip
    content = "\r\n".join(lines).replace("Temperatur", "sensor").encode("cp1252")
    name = await upload(app, content)
    request = {"entity": entity_id, "source": "csv", "upload": name, "zone": "UTC"}
    found = await preview(app, "import", **request)
    assert [c["name"] for c in found["columns"]] == ["Datum", "Fühler", "sensor"]
    assert (found["time"], found["value"]) == (0, 2)
    request |= {"factor": 2, "offset": 1}
    done = await job(app, "import", **request)
    assert done["state"] == "done"
    stored = [r for r in await rows(influx, entity_id) if r[0] < NOW - DAY * SECOND]
    assert len(stored) == 20_000
    assert (stored[0][0], dict(stored[0][2])) == (base * SECOND, {"value": 1.0})
    assert dict(stored[-1][2]) == {"value": 1999.9 * 2 + 1}
    lost = request | {"upload": "other"}
    assert "CSV" in (await preview(app, "import", 400, **lost))["error"]
    bad = await upload(app, b"a;b\n1;2\n")
    assert (
        "Datum"
        in (await preview(app, "import", 400, **request | {"upload": bad}))["error"]
    )


async def test_import_from_statistics(app, ha, influx):
    entity_id = await sensor(app, ha, "care_stats")
    meta = {
        "has_sum": False, "name": None, "source": "recorder",
        "statistic_id": entity_id, "unit_of_measurement": "W",
        "mean_type": 1, "unit_class": "power",
    }  # fmt: skip
    first = datetime(2026, 1, 1, tzinfo=UTC)
    stats = [
        {
            "start": first.replace(hour=h).isoformat(),
            "mean": h,
            "min": h - 1,
            "max": h + 2,
        }
        for h in range(24)
    ]
    await ha.command("recorder/import_statistics", metadata=meta, stats=stats)

    async def known():
        return entity_id in [x["id"] for x in await app.get("statistics")]

    await wait_for(known)
    request = {"entity": entity_id, "source": "statistics"}
    # Home Assistant writes them in the background
    await asyncio.sleep(3)
    assert (await preview(app, "import", **request))["count"] == 24
    await job(app, "import", **request)
    found = [r for r in await rows(influx, entity_id) if r[0] < NOW - DAY * SECOND]
    assert len(found) == 24
    assert found[5][0] == int(first.timestamp() + 5 * 3600) * SECOND
    assert dict(found[5][2]) == {"value": 5, "logger_min": 4, "logger_max": 7}


async def test_condense(app, ha, influx):
    entity_id = await sensor(app, ha, "care_condense")
    # 30 days every minute, 20 of them older than 10 days
    start = NOW - 30 * DAY * SECOND
    lines = [
        f"{tags(entity_id)} value={i % 60},extra={i % 3},zahl={i}i "
        f"{start + i * 60 * SECOND}"
        for i in range(30 * 1440 - 90)
    ]
    # Points of an earlier migration are a series of their own
    lines += [
        f"{tags(entity_id)},source=iobroker value=7 {start - i * 60 * SECOND}"
        for i in range(1, 1441)
    ]
    await write(influx, lines)
    await asyncio.sleep(1.5)
    before = await rows(influx, entity_id)
    request = {"entity": entity_id, "days": 10, "seconds": 300}
    plan = await preview(app, "condense", **request)
    assert (plan["before"], plan["after"]) == (21 * 1440, 21 * 288)
    assert plan["example"] == entity_id
    assert [len(chart["points"]) > 20 for chart in plan["charts"]] == [True, True]
    # Six hours, also if the last quarter of the day has just begun
    assert plan["to"] - plan["from"] >= 5.5 * 3_600_000
    assert await rows(influx, entity_id) == before

    done = await job(app, "condense", **request)
    assert done["text"] == "Aus 30.240 Werten wurden 6.048."
    after = await rows(influx, entity_id)
    limit = NOW - 10 * DAY * SECOND
    assert [r for r in after if r[0] >= limit] == [r for r in before if r[0] >= limit]
    old = [r for r in after if r[0] < limit]
    assert len(old) == 21 * 288
    assert dict(old[288][2]) == {
        "value": 2, "logger_min": 0, "logger_max": 4, "extra": 0.8, "zahl": 4,
    }  # fmt: skip
    assert {dict(r[1]).get("source") for r in old[:288]} == {"iobroker"}
    # The same mean for a day, taken directly from the database
    day = f"time >= {start + DAY * SECOND} AND time < {start + 2 * DAY * SECOND}"
    mean = (await influx.query(f'SELECT mean("value") FROM "{entity_id}" WHERE {day}'))[0]
    assert mean["values"][0][1] == pytest.approx(29.5)
    # Again: nothing to do
    assert "nichts" in (await job(app, "condense", **request))["text"]

    # No single edit below an undo that would bring the old points back
    entry = next(e for e in await app.get("journal") if e["action"] == "condense")
    await job(app, "undo", id=entry["id"])
    assert await rows(influx, entity_id) == before


async def test_condense_by_rule(app, ha, influx):
    entity_id = await sensor(app, ha, "care_rule", state_class="total_increasing")
    start = NOW - 6 * DAY * SECOND
    lines = [
        f"{tags(entity_id)} value={i / 100} {start + i * 60 * SECOND}"
        for i in range(4 * 1440)
    ]
    await write(influx, lines)
    # The present value of the sensor has to be stored before counting
    await asyncio.sleep(1.5)
    request = {"entity": entity_id, "days": 5, "seconds": 900}
    await job(app, "condense", **request, rule=True)
    assert entity_id in [r["id"] for r in await app.get("condense")]
    assert (await app.get(f"entities/{entity_id}"))["condense"]["seconds"] == 900
    count = len(await rows(influx, entity_id))
    # Nothing is old enough for another whole day
    assert "nichts" in (await job(app, "rules"))["text"]
    assert len(await rows(influx, entity_id)) == count
    # A day later, simulated by an older mark
    await app.stop()
    path = app.folder / "settings.json"
    settings = json.loads(path.read_text())
    rule = settings["entities"][entity_id]["condense"]
    rule["days"], rule["done"] = 1, rule["done"]
    path.write_text(json.dumps(settings))
    await app.start()

    async def ready():
        return (await app.get("status"))["influx"]["connected"]

    await wait_for(ready)
    await job(app, "rules")
    found = [r for r in await rows(influx, entity_id) if r[0] < NOW - 2 * DAY * SECOND]
    assert len(found) == 4 * 96
    # A counter keeps the last reading of each slot
    assert dict(found[0][2]) == {"value": 0.14}
    await app.request("POST", "condense/stop", {"id": entity_id})
    assert await app.get("condense") == []


async def test_condense_refuses_texts(app, ha, influx):
    await ha.state("sensor.care_text", "Automatik")
    await app.enable("sensor.care_text")
    request = {"entity": "sensor.care_text", "days": 10, "seconds": 300}
    error = (await preview(app, "condense", 400, **request))["error"]
    assert "Texte" in error


async def test_job_survives_an_outage_and_a_cancel(app, ha, influx):
    entity_id = await sensor(app, ha, "care_outage")
    start = NOW - 40 * DAY * SECOND
    lines = [
        f"{tags(entity_id)} value={i % 97} {start + i * 20 * SECOND}"
        for i in range(30 * 4320)
    ]
    await write(influx, lines)
    await asyncio.sleep(1.5)
    before = await rows(influx, entity_id)
    request = {"kind": "condense", "entity": entity_id, "days": 5, "seconds": 60}
    # Cancelled in the middle: everything is as before
    await app.request("POST", "job", request)
    await asyncio.sleep(1)
    error = await app.request("POST", "job", request, 400)
    assert "läuft oder wartet schon" in error["error"]
    busy = {"from": 0, "to": 1}
    error = await app.request("POST", f"entities/{entity_id}/delete", busy, 400)
    assert "Gerade läuft" in error["error"]
    await app.request("POST", "job/cancel", {})

    async def over():
        found = (await app.get("job"))["job"]
        return found if found["state"] != "running" else None

    assert (await wait_for(over, 60))["state"] == "cancelled"
    assert await rows(influx, entity_id) == before
    # The database is away for some seconds, the job waits
    await app.request("POST", "job", request)
    await asyncio.sleep(1)
    await app.influx.unplug()
    await asyncio.sleep(3)
    waiting = (await app.get("job"))["job"]
    assert (waiting["state"], waiting["waits"]) == ("running", "InfluxDB")
    await app.influx.plug()
    found = await wait_for(over, 90)
    assert found["state"] in ("done", "failed"), found
    stored = await rows(influx, entity_id)
    if found["state"] == "done":
        assert len([r for r in stored if r[0] < NOW - 9 * DAY * SECOND]) < 31 * 1440 + 1
    else:
        # Reading was interrupted: everything was put back
        assert stored == before
    # Killed in the middle: the log offers to put everything back
    if found["state"] == "done":
        await job(app, "undo", id=(await app.get("journal"))[0]["id"])
        assert await rows(influx, entity_id) == before
    await app.request("POST", "job", request)
    await asyncio.sleep(1.2)
    await app.stop(kill=True)
    await app.start()

    async def ready():
        return (await app.get("status"))["influx"]["connected"]

    await wait_for(ready)
    entry = (await app.get("journal"))[0]
    assert entry["state"] == "interrupted", entry
    messages = (await app.get("status"))["messages"]
    assert [m["target"] for m in messages if m["kind"] == "interrupted"] == [entry["id"]]
    await job(app, "undo", id=entry["id"])
    assert await rows(influx, entity_id) == before


async def test_outliers(app, ha, influx):
    entity_id = await sensor(app, ha, "care_outliers", unit_of_measurement="°C")
    start = NOW - 5 * DAY * SECOND
    values = [20 + (i % 10) / 10 for i in range(1000)]
    values[100], values[101], values[500] = 85, 85, -127
    # A real change that stays is no outlier
    values[800:] = [value + 30 for value in values[800:]]
    lines = [
        f"{tags(entity_id)} value={v} {start + i * 60 * SECOND}"
        for i, v in enumerate(values)
    ]
    await write(influx, lines)
    await asyncio.sleep(1.5)
    before = await rows(influx, entity_id)
    base = {"entity": entity_id, "from": start // 1_000_000}
    found = await preview(app, "outliers", **base)
    assert (found["min"], found["max"], found["points"]) == (-127, 85, [])
    found = await preview(app, "outliers", **base, low=-30, high=60)
    assert [p["value"] for p in found["points"]] == [85, 85, -127]
    assert found["points"][0]["before"] == 20.9
    found = await preview(app, "outliers", **base, jump=15)
    assert [p["value"] for p in found["points"]] == [85, 85, -127]
    await job(app, "outliers", entity=entity_id, points=found["points"])
    assert len(await rows(influx, entity_id)) == len(before) - 3
    await job(app, "undo", id=(await app.get("journal"))[0]["id"])
    assert await rows(influx, entity_id) == before


async def test_change_a_range(app, ha, influx):
    entity_id = await sensor(app, ha, "care_change")
    start = NOW - 3 * DAY * SECOND
    lines = [
        f"{tags(entity_id)} value={i},akku={i}i {start + i * 60 * SECOND}"
        for i in range(12_000 // 4)
    ]
    await write(influx, lines)
    await asyncio.sleep(1.5)
    before = await rows(influx, entity_id)
    part = {
        "entity": entity_id,
        "from": start // 1_000_000 + 60_000,
        "to": start // 1_000_000 + 119_999 + 60_000 * 98,
    }
    plan = await preview(app, "change", **part, action="scale", factor=0.001)
    assert plan["count"] == 99
    assert await rows(influx, entity_id) == before
    await job(app, "change", **part, action="scale", factor=0.001, offset=1)
    found = await rows(influx, entity_id)
    assert len(found) == len(before)
    assert dict(found[50][2]) == {"value": 1.05, "akku": 50, "logger_corrected": True}
    assert found[0] == before[0] and found[100:] == before[100:]
    await job(app, "undo", id=(await app.get("journal"))[0]["id"])
    assert await rows(influx, entity_id) == before
    # An attribute that is a whole number in InfluxDB
    await job(app, "change", **part, action="scale", factor=0.5, field="akku")
    assert dict((await rows(influx, entity_id))[51][2])["akku"] in (25, 26)
    await job(app, "undo", id=(await app.get("journal"))[0]["id"])
    await job(app, "change", **part, action="set", value="12,5")
    found = await rows(influx, entity_id)
    assert {dict(r[2])["value"] for r in found[1:100]} == {12.5}
    await job(app, "undo", id=(await app.get("journal"))[0]["id"])
    await job(app, "change", **part, action="delete")
    assert len(await rows(influx, entity_id)) == len(before) - 99
    await job(app, "undo", id=(await app.get("journal"))[0]["id"])
    assert await rows(influx, entity_id) == before
    wrong = await job(app, "change", fails=True, **part, action="set", value="abc")
    assert "Zahl" in wrong["error"]
    assert await rows(influx, entity_id) == before


async def test_drop_measurements(app, ha, influx):
    entity_id = await sensor(app, ha, "care_drop")
    start = NOW - 3 * DAY * SECOND
    odd = 'alt "neu", a=b'
    escaped = 'alt\\ "neu"\\,\\ a=b'
    await write(
        influx,
        [f'{escaped},ort=x wert={i},text_="t" {start + i}' for i in range(20)]
        + [f"{tags(entity_id)} value={i} {start + i * HOUR}" for i in range(50)],
    )
    listed = {m["name"]: m for m in await app.get("measurements")}
    assert listed[entity_id]["entity"] == entity_id
    assert listed[odd]["entity"] is None
    await asyncio.sleep(1.5)
    before = await rows(influx, 'alt \\"neu\\", a=b'), await rows(influx, entity_id)
    names = [odd, entity_id]
    plan = await preview(app, "drop", names=names)
    assert plan["names"][0] == {"name": odd, "count": 20, "foreign": False}
    assert plan["space"] is True
    await job(app, "drop", names=names, stop=True)
    assert not {odd, entity_id} & {m["name"] for m in await app.get("measurements")}
    assert (await app.get(f"entities/{entity_id}"))["on"] is False
    entries = [e for e in await app.get("journal") if e["action"] == "drop"]
    assert len(entries) == 2 and entries[0]["group"] == entries[1]["group"]
    # One undo brings back both
    await job(app, "undo", id=entries[0]["id"])
    after = await rows(influx, 'alt \\"neu\\", a=b'), await rows(influx, entity_id)
    assert after[0] == before[0]
    assert after[1][: len(before[1])] == before[1]
    # Without a copy there is nothing to undo
    await job(app, "drop", names=[odd], backup=False)
    assert odd not in {m["name"] for m in await app.get("measurements")}
    assert not [e for e in await app.get("journal") if e["measurement"] == odd]


async def test_counter_is_checked_live(app, ha, influx):
    entity_id = "sensor.care_counter"
    counter = {"state_class": "total_increasing", "unit_of_measurement": "kWh"}
    await ha.state(entity_id, 500, **counter)
    await app.enable(entity_id)
    assert (await app.get(f"entities/{entity_id}"))["counter"] is True
    for value in (501, 0, 502):
        await ha.state(entity_id, value, **counter)
    await asyncio.sleep(2)
    assert await influx.values(entity_id) == [500, 501, 502]
    held = [h for h in await app.get("held") if h["entity"] == entity_id]
    assert [(h["state"], h["before"], h["after"]) for h in held] == [("0", 501, 502)]
    messages = (await app.get("status"))["messages"]
    assert "held" in [m["kind"] for m in messages]
    # Written after all, with its original time
    body = {"ids": [held[0]["id"]], "write": True}
    assert (await app.request("POST", "held", body))["count"] == 1
    assert await influx.values(entity_id) == [500, 501, 0, 502]
    assert [h for h in await app.get("held") if h["entity"] == entity_id] == []
    # Another entity without the class is not checked
    other = await sensor(app, ha, "care_unchecked", 300)
    for value in (0, 305):
        await ha.state(other, value, state_class="measurement")
    await asyncio.sleep(2)
    assert await influx.values(other) == [300, 0, 305]


async def test_counter_is_checked_in_a_gap(app, ha, influx):
    """The same check for values that come from the history after a restart."""
    entity_id = "sensor.care_counter_gap"
    counter = {"state_class": "total_increasing", "unit_of_measurement": "kWh"}
    await ha.state(entity_id, 100, **counter)
    await app.enable(entity_id)
    await asyncio.sleep(2)
    await app.stop()
    for value in (101, 0, 102):
        await ha.state(entity_id, value, **counter)
    await app.start()

    async def filled():
        return await influx.values(entity_id) == [100, 101, 102]

    await wait_for(filled, 40)
    held = [h for h in await app.get("held") if h["entity"] == entity_id]
    assert [h["state"] for h in held] == ["0"]


async def test_activity_and_sparks(app, ha, influx):
    entity_id = await sensor(app, ha, "care_busy")
    for i in range(20):
        await ha.state(entity_id, i, state_class="measurement")
    await asyncio.sleep(2)
    found = await app.get("activity")
    assert len(found["hours"]) == 24
    assert sum(count for _, count in found["hours"]) >= 20
    assert {"id": entity_id, "name": entity_id, "count": 21} in found["writers"]
    assert found["sizes"] and found["sizes"][-1][1] >= 0
    assert entity_id in await app.get("sparks")


async def test_problem_sensor(ha, app):
    async def exists():
        states = await ha.command("get_states")
        return next(
            (
                s
                for s in states
                if s["entity_id"] == "binary_sensor.influx_logger_problem"
            ),
            None,
        )

    found = await wait_for(exists)
    assert found["attributes"]["device_class"] == "problem"
    assert found["state"] in ("on", "off")


async def test_long_ranges_are_read_completely(app, influx):
    """The windows skip long pauses and lose nothing where many values are close."""
    name = "sensor.live_windows"
    start = NOW - 900 * DAY * SECOND
    dense = [start + i * SECOND // 10 for i in range(23_000)]
    sparse = [start + (500 + 40 * i) * DAY * SECOND for i in range(9)]
    lines = [f"{name},source={tag} value=1 {ts}" for ts in dense for tag in "ab"]
    lines += [f"{name},source=a value=2 {ts}" for ts in sparse]
    await write(influx, lines)
    connection = Connection(INFLUX_URL, DATABASE, "admin", "admin")
    client = InfluxV1(influx.session, connection)

    async def read(first, last, condition=""):
        return [
            (point.ts, point.tags["source"])
            async for points in client.iter_points(name, first, last, condition)
            for point in points
        ]

    everything = sorted([(ts, tag) for ts in dense for tag in "ab"]) + [
        (ts, "a") for ts in sparse
    ]
    assert sorted(await read(0, 2**62)) == everything
    assert sorted(await read(dense[5], sparse[3])) == [
        x for x in everything if dense[5] <= x[0] <= sparse[3]
    ]
    only = await read(0, 2**62, " AND \"source\" = 'b'")
    assert only == [(ts, "b") for ts in dense]
