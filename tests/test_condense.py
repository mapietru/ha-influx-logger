"""Condensing of old values."""

import itertools
import random

from influx_logger.condense import Condenser, Thinner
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


def thin(points, seconds=600):
    thinner = Thinner(seconds)
    thinner.add(points)
    assert thinner.before == len(points)
    return thinner.take()


def test_equal_values_keep_first_and_last():
    values = "0000001111110000111"
    points = [point(i * 60, float(x)) for i, x in enumerate(values)]
    found = thin(points, 3600)
    assert "".join(str(int(p.fields["value"])) for p in found) == "00110011"
    assert [p.ts for p in found] == [
        START + i * 60 * SECOND for i in (0, 5, 6, 11, 12, 15, 16, 18)
    ]
    # Single changes and different values are not touched
    points = [point(i, float(i % 2)) for i in range(9)]
    assert thin(points) == points


def test_equal_values_stay_at_least_every_few_minutes():
    points = [point(i * 60, 5.0) for i in range(61)]
    found = thin(points)
    assert [(p.ts - START) // SECOND // 60 for p in found] == [0, 10, 20, 30, 40, 50, 60]
    # Irregular times: the distance is never larger than asked for
    chance = random.Random(3)
    seconds = sorted(chance.sample(range(20_000), 900))
    found = thin([point(s, 5.0) for s in seconds])
    times = [(p.ts - START) // SECOND for p in found]
    gaps = [b - a for a, b in itertools.pairwise(seconds)]
    limit = max(600, *gaps)
    assert all(b - a <= limit for a, b in itertools.pairwise(times))
    assert (times[0], times[-1]) == (seconds[0], seconds[-1])
    assert len(found) < 80


def test_equal_values_leave_an_outage_visible():
    points = [point(i * 60, 5.0) for i in (*range(5), *range(100, 105))]
    assert [(p.ts - START) // SECOND // 60 for p in thin(points)] == [0, 4, 100, 104]


def test_equal_values_compare_every_field():
    # Another attribute is another value, a mark of the app is not
    points = [
        point(0, 5.0, level=1),
        point(1, 5.0, level=1, logger_repeated=True),
        point(2, 5.0, level=1),
        point(3, 5.0, level=2),
        point(4, 5.0, level=2),
    ]
    assert thin(points) == [points[0], *points[2:]]
    # A condensed value with other extremes is not equal
    points = [point(i, 5.0, logger_min=float(i), logger_max=9.0) for i in range(3)]
    assert thin(points) == points
    # Texts and switches, each series on its own
    points = [
        Point("m", {"s": s}, {"state": "on", "value": 1.0}, START + i * SECOND)
        for i in range(5)
        for s in "ab"
    ]
    assert len(thin(points)) == 4


def test_equal_values_can_be_removed_again():
    chance = random.Random(5)
    points = [point(i * 20, float(chance.randint(0, 2) // 2)) for i in range(5000)]
    once = thin(points)
    assert len(once) < 0.9 * len(points)
    assert thin(once) == once
