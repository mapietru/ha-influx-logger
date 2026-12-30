"""Condensing of old values."""

import random

from influx_logger.condense import Condenser
from influx_logger.lineproto import Point
from influx_logger.rules import SECOND
import pytest

START = 1_700_000_100 // 300 * 300 * SECOND
TAGS = {"entity_id": "x"}


def point(second, value, tags=TAGS, integers=(), **fields):
    fields = {"value": value} | fields
    return Point("m", tags, fields, START + second * SECOND, frozenset(integers))


def condense(points, seconds=300, counter=False):
    condenser = Condenser(seconds, counter)
    condenser.add(points)
    assert condenser.before == len(points)
    return condenser.take()


def rows(points):
    return [((p.ts - START) // SECOND, p.fields["value"]) for p in points]


def test_mean_is_weighted_by_time():
    # 10 for 270 s and 100 for 30 s, not (10 + 100 + 100 + 100) / 4
    found = condense(
        [point(0, 10.0), point(270, 100.0), point(280, 100.0), point(290, 100.0)]
    )
    assert rows(found) == [(0, 19.0)]
    assert (found[0].fields["logger_min"], found[0].fields["logger_max"]) == (10, 100)


def test_value_is_carried_into_the_next_slot():
    found = condense(
        [point(0, 10.0), point(10, 10.0), point(450, 20.0), point(500, 20.0)]
    )
    # 300 to 450 s still 10
    assert rows(found) == [(0, 10.0), (300, 15.0)]
    # But not over an outage of hours
    found = condense([point(0, 10.0), point(7350, 20.0), point(7400, 20.0)])
    assert rows(found) == [(0, 10.0), (7200, 20.0)]


def test_single_values_stay_untouched():
    points = [point(7, 1.5, logger_repeated=True), point(301, 2.5, note="a")]
    assert condense(points) == points


def test_counter_keeps_its_last_reading():
    found = condense(
        [
            point(0, 5.0),
            point(100, 5.4),
            point(299, 5.9),
            point(310, 0.0),
            point(400, 0.2),
        ],
        counter=True,
    )
    assert rows(found) == [(299, 5.9), (400, 0.2)]
    assert "logger_min" not in found[0].fields


def test_texts_and_switches_are_not_changed():
    on = Point("m", TAGS, {"state": "on", "value": 1.0}, START)
    off = Point("m", TAGS, {"state": "off", "value": 0.0}, START + SECOND)
    flag = Point("m", TAGS, {"value_bool": True}, START + 2 * SECOND)
    assert condense([on, off, flag]) == [on, off, flag]


def test_attributes_series_and_types():
    other = {"entity_id": "x", "source": "iobroker"}
    found = condense(
        [
            point(0, 1.0, battery=80, load=2.0, integers=["battery"], text_str="a"),
            point(150, 3.0, battery=79, load=4.0, integers=["battery"], text_str="b"),
            point(10, 50.0, other),
            point(20, 70.0, other),
        ]
    )
    by_tag = {p.tags.get("source"): p for p in found}
    assert len(found) == 2
    own = by_tag[None]
    assert own.fields["value"] == 2.0 and own.fields["load"] == 3.0
    # Whole numbers stay whole, texts keep the last one
    assert own.fields["battery"] == 79 and own.int_fields == {"battery"}
    assert own.fields["text_str"] == "b"
    assert by_tag["iobroker"].fields["logger_max"] == 70


def test_condensing_again_keeps_the_extremes():
    points = [point(i * 10, float(i % 7)) for i in range(120)]
    points[33].fields["value"] = 99.0
    small = condense(points, 300)
    assert len(small) == 4
    assert condense(small, 300) == small
    large = condense(small, 3600)
    assert max(p.fields["logger_max"] for p in large) == 99
    assert min(p.fields["logger_min"] for p in large) == 0


@pytest.mark.parametrize("seed", range(5))
def test_energy_is_preserved(seed):
    """The integral of a power is the same before and after."""
    generator = random.Random(seed)
    second, points = 0, [point(0, 500.0)]
    while second < 6 * 3600 - 91:
        second += generator.randint(1, 90)
        points.append(point(second, round(generator.uniform(0, 3000), 1)))
    end = START + 6 * 3600 * SECOND

    def exact():
        ends = [p.ts for p in points[1:]] + [end]
        return sum(
            p.fields["value"] * (e - p.ts) for p, e in zip(points, ends, strict=True)
        )

    # START can be in the middle of an hour, so slots of 5 minutes are used
    found = condense(points)
    assert len(found) == 72
    total = sum(p.fields["value"] * 300 * SECOND for p in found)
    assert total == pytest.approx(exact(), rel=1e-9)


def test_portions_do_not_matter():
    points = [point(i * 7, float(i * i % 31)) for i in range(500)]
    whole = condense(points)
    condenser = Condenser(300)
    for i in range(0, 500, 13):
        condenser.add(points[i : i + 13])
    assert condenser.take() == whole
