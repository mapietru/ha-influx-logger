"""Buffer, undo copies and settings on disk."""

import gzip
import json
import time

from influx_logger.buffer import Buffer
from influx_logger.journal import Journal
from influx_logger.lineproto import Point
from influx_logger.service import corrected_fields
from influx_logger.settings import InvalidSettings, Settings, clean_rules
import pytest


def test_nothing_on_disk_in_normal_operation(tmp_path):
    buffer = Buffer(tmp_path, limit=100)
    for i in range(1000):
        buffer.add([f"m v={i} {i}"])
        assert buffer.take(10) == [f"m v={i} {i}"]
    assert list(tmp_path.iterdir()) == []


def test_put_back_keeps_order(tmp_path):
    buffer = Buffer(tmp_path)
    buffer.add(["1", "2", "3"])
    taken = buffer.take(2)
    buffer.add(["4"])
    buffer.put_back(taken)
    assert buffer.take(10) == ["1", "2", "3", "4"]


def test_full_memory_moves_to_disk_and_survives_restart(tmp_path):
    buffer = Buffer(tmp_path, limit=10)
    buffer.add([str(i) for i in range(10)])
    buffer.add([str(i) for i in range(10, 13)])
    assert (buffer.in_memory, buffer.on_disk) == (3, 10)
    buffer.spill()
    again = Buffer(tmp_path, limit=10)
    assert again.on_disk == 13
    lines = []
    while segment := again.next_segment():
        lines += again.read_segment(segment)
        again.remove_segment(segment)
    assert lines == [str(i) for i in range(13)]
    assert list(tmp_path.iterdir()) == []


def test_oldest_segment_is_dropped(tmp_path):
    buffer = Buffer(tmp_path, limit=2, segments=2)
    for i in range(6):
        buffer.add([str(i)])
    assert (buffer.on_disk, buffer.dropped) == (4, 2)
    assert buffer.read_segment(buffer.next_segment()) == ["2", "3"]


def test_damaged_segment(tmp_path):
    (tmp_path / "00000001-5.lp.gz").write_bytes(b"broken")
    buffer = Buffer(tmp_path)
    assert buffer.read_segment(buffer.next_segment()) == []


def test_journal(tmp_path):
    journal = Journal(tmp_path)
    points = [Point("m", {"a": "b"}, {"value": 1.0, "n": 2}, 5, frozenset({"n"}))]
    copy = journal.begin("m", "delete")
    copy.add(points)
    entry = copy.commit()
    again = Journal(tmp_path)
    assert again.points(again.get(entry.id)) == points
    assert again.touched("m", 5) == {5}
    assert again.touched("m", 6) == set()
    again.get(entry.id).at = 0
    again.purge()
    assert list(tmp_path.iterdir()) == []


def test_settings_file_is_private(tmp_path):
    settings = Settings(tmp_path / "s.json")
    settings.entity("sensor.a")["rules"] = {"repeat_min": 1}
    settings.save()
    assert (tmp_path / "s.json").stat().st_mode & 0o777 == 0o600
    assert Settings(tmp_path / "s.json").rules("sensor.a").repeat_min == 1


@pytest.mark.parametrize(
    "data",
    [
        {"mode": "x"},
        {"block_s": -1},
        {"block_s": "5"},
        {"repeat_min": 0.001},
        {"min_value": 5, "max_value": 1},
        {"decimals": 1.5},
        {"attributes": "x"},
        {"min_delta": float("nan")},
    ],
)
def test_invalid_rules(data):
    with pytest.raises(InvalidSettings):
        clean_rules(data)


def test_corrected_fields():
    assert corrected_fields({"value": 85.0}, "3,4") == {"value": 3.4}
    on = {"state": "on", "value": 1.0}
    assert corrected_fields(on, "0") == {"state": "off", "value": 0.0}
    assert corrected_fields(on, "off") == {"state": "off", "value": 0.0}
    assert corrected_fields({"state": "heat"}, "off") == {"state": "off"}
    bad = {"state": "True", "value": 1.0}
    assert corrected_fields(bad, "0") == {"state": "false", "value": 0.0}
    assert corrected_fields({"value_bool": True}, "off") == {"value_bool": False}
    numbers = {"opening": 2, "closing": 3, "stopped": None}
    moving = {"state": "opening", "value": 2.0}
    assert corrected_fields(moving, "3", numbers) == {"state": "closing", "value": 3.0}
    assert corrected_fields(moving, "closing", numbers) == {
        "state": "closing",
        "value": 3.0,
    }
    with pytest.raises(InvalidSettings):
        corrected_fields(moving, "9", numbers)
    for fields, text in (({"value": 1.0}, "abc"), (on, "abc"), ({"value": 1.0}, "nan")):
        with pytest.raises(InvalidSettings):
            corrected_fields(fields, text)


def test_settings_of_version_0_4_0(tmp_path):
    """Rules of 0.4.0 know no method and no step for every received value."""
    old = {
        "version": 1,
        "defaults": {"mode": "all", "repeat_min": 10, "hold_min": 1},
        "entities": {
            "sensor.energy": {
                "on": True,
                "rules": {"mode": "changes"},
                "condense": {"days": 30, "seconds": 300, "done": 1796148000000000000},
            },
            "switch.pump": {"on": True, "rules": {"mode": "all"}},
        },
    }
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(old))
    settings = Settings(path)
    settings.save()
    new = json.loads(path.read_text())
    assert new["entities"] == old["entities"]
    assert new["defaults"] == old["defaults"]
    rules = settings.rules("switch.pump")
    assert (rules.mode, rules.repeat_min, rules.hold_min) == ("all", 10, 1)


def test_files_of_version_0_3_0(tmp_path):
    """Settings and copies made by 0.3.0, nothing gets lost and no job is waiting."""
    old = {
        "version": 1,
        "connection": {"url": "http://db:8086", "database": "x", "username": "u"},
        "label": "Influx",
        "label_id": "influx",
        "defaults": {"mode": "changes", "repeat_min": 30, "attributes": []},
        "entities": {
            "sensor.power": {
                "manual": True,
                "on": True,
                "since": 1798671778.3,
                "rules": {"min_delta": 1, "decimals": 1, "attributes": ["phase"]},
                "measurement": "old_name",
            },
            "sensor.mode": {"rules": {}, "numbers": {"Eco": 4, "Boost": 9}},
        },
    }
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(old))
    settings = Settings(path)
    settings.save()
    new = json.loads(path.read_text())
    assert new["entities"] == old["entities"]
    assert new["defaults"] == old["defaults"]
    assert not new.get("condense")
    assert settings.rules("sensor.power").repeat_min == 30
    assert settings.rules("sensor.power").min_delta == 1
    assert settings.measurement("sensor.power") == "old_name"

    folder = tmp_path / "undo"
    folder.mkdir()
    number = str(time.time_ns())
    entry = {
        "id": number,
        "measurement": "old_name",
        "action": "delete",
        "at": time.time(),
        "count": 1,
        "start": 5,
        "end": 5,
    }
    (folder / f"{number}.json").write_text(json.dumps(entry))
    with gzip.open(folder / f"{number}.points.gz", "wt") as file:
        file.write('[{"domain": "sensor"}, {"value": 20}, 5, []]\n')
    journal = Journal(folder)
    found = journal.get(number)
    assert [x["id"] for x in journal.everything()] == [number]
    assert [(p.ts, p.fields) for p in journal.points(found)] == [(5, {"value": 20})]


def test_copy_forgets_what_is_not_needed(tmp_path):
    journal = Journal(tmp_path)
    copy = journal.begin("m", "condense")
    first, second, third = (
        [Point("m", {}, {"value": float(n)}, 100 * n + i) for i in range(1, 4)]
        for n in range(3)
    )
    copy.mark()
    copy.add(first)
    copy.secure(0, 99)
    copy.mark()
    copy.add(second)
    copy.rollback()
    copy.mark()
    copy.add(third)
    copy.secure(200, 299)
    entry = copy.commit()
    assert Journal(tmp_path).points(entry) == first + third
    assert (entry.count, entry.start, entry.end) == (6, 1, 203)
    assert entry.ranges == [[0, 99], [200, 299]]


def test_neighbouring_ranges_become_one(tmp_path):
    copy = Journal(tmp_path).begin("m", "map")
    for i in range(3):
        copy.add([Point("m", {}, {"value": 1.0}, i * 10 + 1)])
        copy.secure(i * 10, i * 10 + 9, joined=i == 1)
    assert copy.commit().ranges == [[0, 19], [20, 29]]


def test_protected_measurements_are_stored(tmp_path):
    settings = Settings(tmp_path / "settings.json")
    assert settings.keep == []
    settings.keep = ["forecast"]
    settings.save()
    assert Settings(tmp_path / "settings.json").keep == ["forecast"]
