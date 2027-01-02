"""Queue of the jobs, copies of measurements and the list of the largest ones."""

import asyncio
import time

from conftest import DATABASE, INFLUX_URL, wait_for
from influx_logger.condense import SLOTS
from influx_logger.influx_v1 import Connection, InfluxV1
import pytest
from test_live_care import (  # noqa: F401
    DAY,
    NOW,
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


async def wave(influx, entity_id, days, step=20, extra=""):
    """Values for a number of days, ending two days ago."""
    start = NOW - (days + 2) * DAY * SECOND
    await write(
        influx,
        [
            f"{tags(entity_id)} value={i % 97}{extra} {start + i * step * SECOND}"
            for i in range(days * DAY // step)
        ],
    )


async def start(app, kind, **data):
    return (await app.request("POST", "job", {"kind": kind, **data}))["job"]


async def listed(app, job_id):
    return next(x for x in (await app.get("job"))["jobs"] if x["id"] == job_id)


async def over(app, job_id, timeout=60):
    async def check():
        found = await listed(app, job_id)
        return found if found["state"] not in ("waiting", "running") else None

    return await wait_for(check, timeout)


async def stored(influx, name):
    """Content without the name, to compare a copy with its original."""
    return [(ts, tags_, fields) for ts, tags_, fields in await rows(influx, name)]


async def test_jobs_wait_for_each_other(app, ha, influx):
    first = await sensor(app, ha, "queue_first")
    second = await sensor(app, ha, "queue_second")
    third = await sensor(app, ha, "queue_third")
    await wave(influx, first, 20)
    await wave(influx, second, 2)
    await wave(influx, third, 2)
    await asyncio.sleep(1.5)
    untouched = await rows(influx, third)
    condense = {"days": 1, "seconds": 300}
    a = await start(app, "condense", entity=first, **condense)
    b = await start(app, "condense", entity=second, **condense)
    c = await start(app, "condense", entity=third, **condense)
    assert [x["state"] for x in (a, b, c)] == ["running", "waiting", "waiting"]
    assert (b["title"], b["target"]) == ("Werte verdichten", second)
    # The present job is shown as before, and the number of all
    assert (await app.get("job"))["job"]["id"] == a["id"]
    assert (await app.get("status"))["active"] == 3
    # Twice the same is a mistake
    same = {"kind": "condense", "entity": second, **condense}
    assert "wartet schon" in (await app.request("POST", "job", same, 400))["error"]
    # Strike out the last one, the others go on
    await app.request("POST", "job/cancel", {"id": c["id"]})
    struck = await listed(app, c["id"])
    assert (struck["state"], struck["text"]) == ("cancelled", "Vor dem Start gestrichen.")
    done = [await over(app, x["id"]) for x in (a, b)]
    assert [x["state"] for x in done] == ["done", "done"]
    assert done[0]["ended"] <= done[1]["started"]
    assert len(await rows(influx, second)) < 2 * 288 + 10
    assert await rows(influx, third) == untouched
    assert (await app.get("status"))["active"] == 0


async def test_a_failed_job_does_not_stop_the_queue(app, ha, influx):
    entity_id = await sensor(app, ha, "queue_goes_on")
    await wave(influx, entity_id, 10)
    await asyncio.sleep(1.5)
    a = await start(app, "condense", entity=entity_id, days=1, seconds=60)
    b = await start(app, "drop", names=["forecast_kept", "another"])
    c = await start(app, "condense", entity=entity_id, days=1, seconds=300)
    # Protected while the job was waiting: it has to look again when it starts
    await app.request("POST", "measurements/keep", {"name": "forecast_kept", "on": True})
    found = [await over(app, x["id"]) for x in (a, b, c)]
    assert [x["state"] for x in found] == ["done", "failed", "done"]
    assert "geschützt" in found[1]["error"]
    assert found[1]["target"] == "2 Messreihen"
    await app.request("POST", "measurements/keep", {"name": "forecast_kept", "on": False})


async def test_cancel_only_stops_the_working_job(app, ha, influx):
    entity_id = await sensor(app, ha, "queue_cancel")
    await wave(influx, entity_id, 30)
    await asyncio.sleep(1.5)
    before = await rows(influx, entity_id)
    a = await start(app, "condense", entity=entity_id, days=1, seconds=60)
    b = await start(app, "condense", entity=entity_id, days=20, seconds=3600)
    await app.request("POST", "job/cancel", {"id": a["id"]})
    assert (await over(app, a["id"]))["state"] == "cancelled"
    done = await over(app, b["id"])
    assert done["state"] == "done"
    await job(app, "undo", id=done["entry"])
    assert await rows(influx, entity_id) == before


async def test_waiting_jobs_do_not_start_after_a_restart(app, ha, influx):
    first = await sensor(app, ha, "queue_restart")
    second = await sensor(app, ha, "queue_restart_2")
    await wave(influx, first, 30)
    await wave(influx, second, 2)
    await asyncio.sleep(1.5)
    before = await rows(influx, first), await rows(influx, second)
    a = await start(app, "condense", entity=first, days=1, seconds=60)
    b = await start(app, "condense", entity=second, days=1, seconds=60)
    await asyncio.sleep(0.5)
    await app.stop()
    # No access data of a source or other details of a job on the disk
    assert "seconds" not in (app.folder / "jobs.json").read_text("utf-8")
    await app.start()

    async def ready():
        return (await app.get("status"))["influx"]["connected"]

    await wait_for(ready)
    found = {x["id"]: x for x in (await app.get("job"))["jobs"]}
    assert [found[x["id"]]["state"] for x in (a, b)] == ["failed", "failed"]
    assert "währenddessen beendet" in found[a["id"]]["error"]
    assert "nichts passiert" in found[b["id"]]["error"]
    assert (await app.get("status"))["active"] == 0
    await asyncio.sleep(2)
    after = [r for r in await rows(influx, second) if r[0] <= before[1][-1][0]]
    assert after == before[1]
    # The half job can be taken back
    for entry in await app.get("journal"):
        if entry["state"] == "interrupted":
            await job(app, "undo", id=entry["id"])
    after = [r for r in await rows(influx, first) if r[0] <= before[0][-1][0]]
    assert after == before[0]


async def test_copy_is_exact(app, ha, influx):
    entity_id = await sensor(app, ha, "copy_source", friendly_name="Quelle")
    first = NOW - 400 * DAY * SECOND
    lines = [
        f'{tags(entity_id, "Quelle")} value={i / 7!r},zahl={i}i,text="a {i % 3}",'
        f"ja={str(i % 2 == 0).lower()} {first + i * 90 * SECOND + i % 5}"
        for i in range(30_000)
    ]
    # A tag and a field of the same name, another series and a long pause
    lines += [
        f'{tags(entity_id)},source=iobroker value={i},source="x" {NOW - DAY * SECOND + i}'
        for i in range(500)
    ]
    await write(influx, lines)
    await asyncio.sleep(1.5)
    original = [r for r in await stored(influx, entity_id) if r[0] < NOW]
    plan = await preview(app, "copy", measurement=entity_id)
    name = plan["name"]
    assert name == "sensor.copy_source_kopie"
    assert plan["count"] >= 30_500
    assert plan["charts"][0]["points"]
    done = await job(app, "copy", measurement=entity_id, name=name)
    assert done["made"] == name
    assert [r for r in await stored(influx, name) if r[0] < NOW] == original
    types = [
        dict((await influx.query(f'SHOW FIELD KEYS FROM "{x}"'))[0]["values"])
        for x in (entity_id, name)
    ]
    assert types[0] == types[1]
    # Nothing new is written into the copy
    size = len(await rows(influx, name))
    await ha.state(entity_id, 4711, unit_of_measurement="W", state_class="measurement")
    await asyncio.sleep(2)
    assert len(await rows(influx, name)) == size
    # It is listed with its kind, but can't be switched on
    row = next(e for e in await app.get("entities") if e["id"] == name)
    assert (row["name"], row["unit"], row["on"]) == ("Quelle, Kopie", "W", False)
    assert row["copy"]["of"] == entity_id and row["copy"]["done"]
    error = await app.request("POST", f"entities/{name}/enabled", {"on": True}, 400)
    assert "nicht aufgezeichnet" in error["error"]
    error = await app.request("PUT", f"entities/{name}", {"rules": {}}, 400)
    assert "nicht aufgezeichnet" in error["error"]
    other = await sensor(app, ha, "copy_other")
    body = {"rules": {}, "measurement": name}
    error = await app.request("PUT", f"entities/{other}", body, 400)
    assert "liegt eine Kopie" in error["error"]
    # Each name only once
    again = {"kind": "copy", "measurement": entity_id, "name": name}
    assert (
        "gibt es schon" in (await app.request("POST", "job/preview", again, 400))["error"]
    )
    taken = {"kind": "copy", "measurement": entity_id, "name": other}
    assert (
        "Bitte einen anderen"
        in (await app.request("POST", "job/preview", taken, 400))["error"]
    )
    assert (await preview(app, "copy", measurement=entity_id))["name"] == name + "_2"


async def test_jobs_on_a_copy_leave_the_original_alone(app, ha, influx):
    entity_id = await sensor(app, ha, "copy_jobs")
    await app.rules(entity_id, decimals=1)
    await wave(influx, entity_id, 5, extra=",extra=1")
    await asyncio.sleep(1.5)
    original = await rows(influx, entity_id)
    name = (await job(app, "copy", measurement=entity_id, name="test kopie"))["made"]
    copied = await rows(influx, name)
    detail = await app.get(f"entities/{name}")
    assert (detail["kind"], detail["rules"]) == ("number", {"decimals": 1})
    # Condense, also with a rule, which would never find anything to do
    request = {"entity": name, "days": 1, "seconds": 10, "method": "mean"}
    plan = await preview(app, "condense", **(request | {"seconds": 300}))
    assert plan["before"] > 10 * plan["after"]
    done = await job(app, "condense", rule=True, **(request | {"seconds": 300}))
    assert done["target"].endswith(", Kopie")
    assert not [x for x in await app.get("condense") if x["id"] == name]
    assert len(await rows(influx, name)) < len(copied) / 10
    # Compare with the original, means are nearly the same
    span = {"from": (NOW - 6 * DAY * SECOND) // 10**6, "to": NOW // 10**6}
    found = await app.request(
        "POST", "compare", {"entity": name, "measurement": entity_id, **span}
    )
    assert found["count"] > 100 and abs(found["mean"]) < 3
    await job(app, "undo", id=done["entry"])
    assert await rows(influx, name) == copied
    # Single values, a range and a take-over
    values = await app.get(f"entities/{name}/values?from=0&to={NOW // 10**6}&all=1")
    point = values["points"][0]
    body = {"time": point["time"], "tags": point["tags"], "values": {"": "12,5"}}
    await app.request("POST", f"entities/{name}/correct", body)
    await job(app, "change", entity=name, action="scale", factor=2, offset=1, **span)
    await job(app, "change", entity=name, action="delete", field="", **span)
    plan = {"source": "influx", "measurement": entity_id, "mode": "replace"}
    await job(app, "import", entity=name, **plan)
    taken = {tuple(t for t in r[1] if t[0] != "source") for r in await rows(influx, name)}
    assert taken <= {tuple(r[1]) for r in copied}
    assert await rows(influx, entity_id) == original


async def test_numbers_of_a_copy_are_its_own(app, ha, influx):
    entity_id = "sensor.copy_texts"
    await ha.state(entity_id, "Heizen")
    await app.enable(entity_id)
    first = NOW - 3 * DAY * SECOND
    await write(
        influx,
        [
            f'{tags(entity_id)} state="{("Heizen", "Ruhe")[i % 2]}" {first + i * MINUTE}'
            for i in range(100)
        ],
    )
    await asyncio.sleep(1.5)
    await job(app, "copy", measurement=entity_id, name="sensor.copy_texts_kopie")
    name = "sensor.copy_texts_kopie"
    numbers = {"Heizen": 4, "Ruhe": 2}
    plan = await preview(app, "map", entity=name, numbers=numbers)
    assert plan["count"] >= 100
    await job(app, "map", entity=name, numbers=numbers)
    assert (await app.get(f"entities/{name}"))["numbers"] == numbers
    assert 4 not in (await app.get(f"entities/{entity_id}"))["numbers"].values()
    assert not [r for r in await rows(influx, entity_id) if "value" in dict(r[2])]
    # No proposal for other numbers because of a copy
    assert name not in {x["id"] for x in await app.get("numbers")}


async def test_delete_a_copy_and_bring_it_back(app, ha, influx):
    entity_id = await sensor(app, ha, "copy_drop")
    await wave(influx, entity_id, 1)
    await asyncio.sleep(1.5)
    name = (await job(app, "copy", measurement=entity_id))["made"]
    copied = await rows(influx, name)

    async def names():
        return {e["id"] for e in await app.get("entities") if e.get("copy")}

    assert name in await names()
    done = await job(app, "drop", names=[name])
    assert name not in await names()
    # The name stays reserved as long as the old values can come back
    wanted = {"kind": "copy", "measurement": entity_id, "name": name}
    assert "Protokoll" in (await app.request("POST", "job/preview", wanted, 400))["error"]
    await job(app, "undo", id=done["entry"])
    assert name in await names()
    assert await rows(influx, name) == copied
    await job(app, "drop", names=[name], backup=False)
    assert name not in await names()
    assert name not in {m["name"] for m in await app.get("measurements")}
    # Gone for good, so the name is free again
    await job(app, "copy", measurement=entity_id, name=name)
    assert len(await rows(influx, name)) >= len(copied)


async def test_cancelled_and_partial_copies(app, influx):
    source = "fremde_reihe"
    first = NOW - 300 * DAY * SECOND
    await write(
        influx,
        [f"{source},a=b wert={i} {first + i * 60 * SECOND}" for i in range(400_000)],
    )
    begun = await start(app, "copy", measurement=source)
    await app.request("POST", "job/cancel", {"id": begun["id"]})
    found = await over(app, begun["id"])
    assert found["state"] == "cancelled"
    listed_ = {m["name"] for m in await app.get("measurements")}
    assert not {x for x in listed_ if x.startswith(source + "_")}
    assert not [e for e in await app.get("entities") if e["id"].startswith(source)]
    # Only a part, from a measurement without any entity
    span = {
        "from": (first + 10 * DAY * SECOND) // 10**6,
        "to": (first + 11 * DAY * SECOND) // 10**6 - 1,
    }
    done = await job(app, "copy", measurement=source, name="fremde_reihe_teil", **span)
    assert done["text"] == "1.440 Werte nach fremde_reihe_teil kopiert."
    assert len(await rows(influx, "fremde_reihe_teil")) == 1440
    empty = {"kind": "copy", "measurement": source, "from": 1, "to": 2}
    assert (
        "keine Werte" in (await app.request("POST", "job/preview", empty, 400))["error"]
    )
    for bad in ("a/b", 'a"b', "x" * 201):
        body = {"kind": "copy", "measurement": source, "name": bad}
        await app.request("POST", "job/preview", body, 400)


async def test_copy_cut_off_by_a_crash(app, influx):
    source = "fremde_reihe_lang"
    first = NOW - 300 * DAY * SECOND
    for k in range(4):
        await write(
            influx,
            [f"{source} wert={i} {first + i * 15 * SECOND}"
             for i in range(k * 400_000, (k + 1) * 400_000)],
        )  # fmt: skip
    await start(app, "copy", measurement=source, name="abgebrochen")
    await asyncio.sleep(0.7)
    await app.stop(kill=True)
    await app.start()

    async def ready():
        return (await app.get("status"))["influx"]["connected"]

    await wait_for(ready)
    row = next(e for e in await app.get("entities") if e["id"] == "abgebrochen")
    assert row["copy"]["done"] is False
    await job(app, "drop", names=["abgebrochen"], backup=False)
    assert not [e for e in await app.get("entities") if e["id"] == "abgebrochen"]
    assert "abgebrochen" not in {m["name"] for m in await app.get("measurements")}


@pytest.mark.parametrize("seconds", [5, 10])
async def test_condense_to_short_slots(app, ha, influx, seconds):
    """Against the means that the database calculates itself."""
    assert seconds in SLOTS
    entity_id = await sensor(app, ha, f"short_{seconds}")
    first = (NOW - 3 * DAY * SECOND) // (60 * SECOND) * 60 * SECOND
    data = {first + i * SECOND: float(i * 7 % 31) for i in range(20_000)}
    await write(influx, [f"{tags(entity_id)} value={x} {ts}" for ts, x in data.items()])
    await asyncio.sleep(1.5)
    request = {"entity": entity_id, "days": 1, "seconds": seconds}
    plan = await preview(app, "condense", **request)
    assert (plan["before"], plan["after"]) == (20_000, 20_000 // seconds)
    await job(app, "condense", **request)
    slot = seconds * SECOND
    found = {
        ts: dict(fields)
        for ts, _, fields in await rows(influx, entity_id)
        if ts < first + 20_000 * SECOND
    }
    assert sorted(found) == [first + i * slot for i in range(20_000 // seconds)]
    for begin, fields in found.items():
        inside = [data[begin + i * SECOND] for i in range(seconds)]
        assert fields["value"] == pytest.approx(sum(inside) / seconds)
        assert fields["logger_min"] == min(inside)
        assert fields["logger_max"] == max(inside)


async def test_many_short_slots_are_estimated(app, ha, influx, monkeypatch, tmp_path):
    """Counting millions of slots takes too long, samples come close."""
    import influx_logger.care as care

    entity_id = await sensor(app, ha, "estimate")
    await wave(influx, entity_id, 20, step=7)
    await asyncio.sleep(1)
    client = InfluxV1(influx.session, Connection(INFLUX_URL, DATABASE, "admin", "admin"))
    plan = care._Condensing([entity_id], 1, 10, NOW - DAY * SECOND, False)
    fake = type("Fake", (), {"_influx": client})()
    old = await client.count(entity_id, ["value"], 0, plan.end - 1)
    exact, is_exact = await care.Care._count_slots(fake, entity_id, old, plan)
    assert is_exact
    monkeypatch.setattr(care, "MOST_SLOTS", 20_000)
    estimated, is_exact = await care.Care._count_slots(fake, entity_id, old, plan)
    assert not is_exact
    assert estimated == pytest.approx(exact, rel=0.03)


async def test_largest_measurements(app, ha, influx):
    big = await sensor(app, ha, "size_big")
    small = await sensor(app, ha, "size_small")
    await wave(influx, big, 30, step=10, extra=",a=1,b=2")
    await wave(influx, small, 1, step=60)
    await asyncio.sleep(1.5)

    async def counted():
        found = await app.get("sizes")
        return found if not found["running"] and found["items"] else None

    await app.request("POST", "sizes", {})
    found = await wait_for(counted, 60)
    items = {x["name"]: x for x in found["items"]}
    shares = [x["share"] for x in found["items"]]
    assert shares == sorted(shares, reverse=True)
    assert sum(shares) == pytest.approx(1)
    assert items[big]["points"] >= 30 * 8640 and items[big]["fields"] >= 3
    assert items[big]["share"] > 30 * items[small]["share"]
    assert (items[big]["entity"], items[big]["number"]) == (big, True)
    total = (await app.get("database"))["size"]
    if total:
        sizes = sum(x["size"] for x in found["items"])
        assert sizes == pytest.approx(total, rel=0.2)
    # After a job only the changed measurement is counted again
    await job(app, "drop", names=[big], backup=False)
    await app.get("sizes")

    async def renewed():
        found = await app.get("sizes")
        names = {x["name"]: x for x in found["items"]}
        return names if not found["running"] and big not in names else None

    names = await wait_for(renewed, 20)
    assert names[small]["points"] == items[small]["points"]
    # Remembered after a restart
    assert "size_small" in (app.folder / "sizes.json").read_text("utf-8")


async def test_progress_counts_values(app, ha, influx):
    """Not the number of entities: with one of them nothing would move."""
    first = await sensor(app, ha, "progress_first")
    await wave(influx, first, 30, step=5)
    await asyncio.sleep(1.5)
    job = await start(app, "condense", entity=first, days=1, seconds=300)
    seen = []

    async def finished():
        found = await listed(app, job["id"])
        seen.append(found)
        return found if found["state"] != "running" else None

    done = await wait_for(finished, 60)
    assert done["state"] == "done" and done["done"] == done["total"] == 30 * DAY // 5
    assert done["step"] == "" and done["took"] > 0
    working = [x["done"] for x in seen if 0 < x["done"] < x["total"]]
    assert len(set(working)) > 2 and working == sorted(working)
    steps = {x["step"] for x in seen if x["state"] == "running" and x["step"]}
    assert steps and all(len(x) == 7 and x[2] == "." for x in steps), steps

    # Several of them: which one, and values again
    mode = "input_select.progress_mode"
    for name in (mode, "input_select.progress_other"):
        await ha.state(name, "a", options=["a", "b"])
        await app.enable(name)
    begin = NOW - 30 * DAY * SECOND
    await write(
        influx,
        [
            f'{tags(mode)} state="{"ab"[i % 2]}" {begin + i * MINUTE}'
            for i in range(40_000)
        ],
    )
    await asyncio.sleep(1.5)
    job = await start(app, "steps", entity="", seconds=0)
    seen.clear()
    done = await wait_for(finished, 60)
    assert done["state"] == "done", done
    assert done["done"] == done["total"] >= 40_000
    steps = [x["step"] for x in seen]
    assert any(x.startswith(f"{mode}, ") and " von " in x for x in steps), set(steps)


async def test_somebody_else_writes(app, ha, influx):
    """Switched off here, but the values go on. They are not unused."""
    entity_id, quiet = "sensor.foreign_on", "sensor.foreign_off"
    attributes = {"unit_of_measurement": "W", "state_class": "measurement"}
    for name in (entity_id, quiet):
        await ha.state(name, 1, **attributes)
        await app.enable(name)
    await asyncio.sleep(2)
    for name in (entity_id, quiet):
        await app.request("POST", f"entities/{name}/enabled", {"on": False})

    async def found():
        rows_ = {x["name"]: x["foreign"] for x in await app.get("measurements")}
        writers = {x["id"]: x["writer"] for x in await app.get("entities")}
        return [rows_[x] for x in (entity_id, quiet)], [
            writers[x] for x in (entity_id, quiet)
        ]

    # Only our own last values
    assert await found() == ([False, False], ["", ""])
    later = time.time_ns() + 60 * SECOND
    await write(
        influx, [f"{tags(entity_id)} value=5 {later}", f"foreign.x value=1 {later}"]
    )
    assert await found() == ([True, False], ["other", ""])
    assert (await app.get(f"entities/{entity_id}"))["writer"] == "other"
    plan = await preview(app, "drop", names=[entity_id, quiet, "foreign.x"])
    assert [x["foreign"] for x in plan["names"]] == [True, False, True]
    await app.enable(entity_id)
    assert await found() == ([False, False], ["", ""])
    await influx.query('DROP MEASUREMENT "foreign.x"')
