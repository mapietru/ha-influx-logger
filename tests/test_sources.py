"""CSV files and statistics as a source."""

from datetime import datetime
from zoneinfo import ZoneInfo

from influx_logger.sources import (
    CsvFile,
    MemorySource,
    SourceError,
    parse_time,
    parse_value,
    statistics_rows,
)
import pytest

BERLIN = ZoneInfo("Europe/Berlin")


def ns(*parts, zone=BERLIN):
    return int(datetime(*parts, tzinfo=zone).timestamp()) * 1_000_000_000


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-12-30T22:10:05Z", ns(2026, 12, 30, 23, 10, 5)),
        ("2026-12-30T22:10:05.250+00:00", ns(2026, 12, 30, 23, 10, 5) + 250_000_000),
        ("2026-07-01 12:00", ns(2026, 7, 1, 12)),
        ("30.12.2026 23:10:05", ns(2026, 12, 30, 23, 10, 5)),
        ("30.12.26, 23:10", ns(2026, 12, 30, 23, 10)),
        ("1.2.2026", ns(2026, 2, 1)),
        ("1767132605", 1767132605 * 10**9),
        ("1767132605123", 1767132605123 * 10**6),
        ("1767132605123456789", 1767132605123456789),
        ("", None),
        ("21.5", None),
        ("31.02.2026 10:00", None),
        ("sensor.x", None),
    ],
)
def test_times(text, expected):
    assert parse_time(text, BERLIN) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("21.5", 21.5), ("21,5", 21.5), ("-3", -3), ("1.234,5", 1234.5),
        ("1,234.5", 1234.5), ("1.234.567", 1234567), ("21.5 °C", 21.5),
        ("1e3", 1000), ("on", None), ("", None), ("Automatik 2", None),
    ],
)  # fmt: skip
def test_numbers(text, expected):
    assert parse_value(text) == expected


def read(tmp_path, content, only="", encoding="utf-8"):
    path = tmp_path / "x.csv"
    path.write_bytes(content.encode(encoding))
    file = CsvFile(path, BERLIN)
    return file, file.read(only)


def test_german_file(tmp_path):
    lines = "Zeit;Raum;Wert (°C)", "01.02.2025 10:00;Bad;21,5", "01.02.2025 10:05;Bad;21,7"
    content = "\r\n".join([*lines, ";;", ""])
    for encoding in ("utf-8", "utf-8-sig", "cp1252", "utf-16"):
        file, rows = read(tmp_path, content, encoding=encoding)
        assert rows == [
            (ns(2025, 2, 1, 10), {"value": 21.5}),
            (ns(2025, 2, 1, 10, 5), {"value": 21.7}),
        ]
        assert file.columns[2]["name"] == "Wert (°C)"


def test_export_of_home_assistant(tmp_path):
    content = (
        "entity_id,state,last_changed\n"
        "sensor.a,1.5,2025-01-01T00:00:00.000Z\n"
        "sensor.b,7,2025-01-01T00:00:10.000Z\n"
        "sensor.a,unavailable,2025-01-01T00:01:00.000Z\n"
        "binary_sensor.c,on,2025-01-01T00:02:00.000Z\n"
    )
    file, rows = read(tmp_path, content, "sensor.a")
    assert rows == [(ns(2025, 1, 1, 1), {"value": 1.5})]
    assert file.names == ["binary_sensor.c", "sensor.a", "sensor.b"]
    assert file.skipped == 1
    assert read(tmp_path, content, "binary_sensor.c")[1][0][1] == {
        "state": "on",
        "value": 1.0,
    }


def test_date_and_time_apart_and_without_title(tmp_path):
    _, rows = read(tmp_path, "2025-01-01\t10:00:00\t5\n2025-01-01\t11:00:00\t6\n")
    assert rows == [
        (ns(2025, 1, 1, 10), {"value": 5}),
        (ns(2025, 1, 1, 11), {"value": 6}),
    ]


def test_export_of_influxdb(tmp_path):
    content = (
        "name,time,value\nstrom,1735689600000000000,5\nstrom,1735689660000000000,6\n"
    )
    file, rows = read(tmp_path, content)
    assert [row[1]["value"] for row in rows] == [5, 6]
    assert file.names == ["strom"]


@pytest.mark.parametrize(
    "content", ["", "\n\n", "a;b\n1;2\n", "Zeit\n01.01.2025 10:00\n"]
)
def test_useless_files(tmp_path, content):
    with pytest.raises(SourceError):
        read(tmp_path, content)


async def test_memory_source_ranges_and_chart():
    rows = [(i * 1_000_000_000, {"value": float(i % 100)}) for i in range(10_000)]
    rows[5000][1]["value"] = 5000.0
    source = MemorySource(rows)
    assert await source.count([(0, 999), (10**10, 2 * 10**10)]) == 12
    chart = await source.chart(0, 10**13)
    assert len(chart) <= 900
    assert max(value for _, value in chart) == 5000


def test_statistics():
    entry = {"start": 1000, "end": 4600, "mean": 2.0, "min": 1, "max": 5, "state": None}
    assert statistics_rows([entry], False) == [
        (1_000_000_000, {"value": 2.0, "logger_min": 1.0, "logger_max": 5.0})
    ]
    assert statistics_rows([entry], True) == []
    assert statistics_rows([entry | {"state": 7}], True) == [
        (4_600_000_000, {"value": 7})
    ]
