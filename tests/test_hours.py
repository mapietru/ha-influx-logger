"""Hourly values for the statistics of Home Assistant."""

from influx_logger.hours import (
    HOUR_NS,
    Doubt,
    Means,
    both_ways,
    doubts,
    fill,
    join,
    without,
)
from influx_logger.lineproto import Point
import pytest

MINUTE = HOUR_NS // 60


def point(minutes, value, **fields):
    return Point("x", {}, {"value": value, **fields}, minutes * MINUTE)


def means(points, hours=24):
    found = Means(hours * HOUR_NS)
    found.add(points)
    return {ts // HOUR_NS: row for ts, row in found.take().items()}


def readings(*values, start=0):
    return [(i * HOUR_NS, float(x)) for i, x in enumerate(values, start)]


def test_mean_is_weighted_by_time():
    found = means([point(0, 10.0), point(45, 20.0), point(60, 20.0)], hours=1)
    assert found == {0: (12.5, 10, 20)}


def test_value_is_carried_over_short_pauses():
    found = means([point(30, 5.0), point(150, 9.0), point(155, 9.0)])
    assert found == {0: (5, 5, 5), 1: (5, 5, 5), 2: (7, 5, 9)}


def test_long_pause_stays_empty():
    found = means([point(30, 5.0), point(30 + 180, 9.0)])
    assert found == {0: (5, 5, 5), 3: (9, 9, 9)}


def test_nothing_after_the_end():
    found = means([point(30, 5.0), point(60, 9.0), point(130, 1.0)], hours=2)
    assert found == {0: (5, 5, 5), 1: (9, 9, 9)}


def test_old_value_is_over_at_the_full_hour():
    assert means([point(0, 5.0), point(60, 9.0)], 2)[1] == (9, 9, 9)


def test_condensed_points_keep_their_extremes():
    found = means([point(0, 5.0, logger_min=1.0, logger_max=8.0)], 1)
    assert found == {0: (5, 1, 8)}


def test_texts_are_ignored():
    assert means([Point("x", {}, {"state": "on"}, 5)]) == {}


def test_fill():
    rows = {0: (5, 1, 9), 2 * HOUR_NS: (7, 7, 7), 6 * HOUR_NS: (8, 8, 8)}
    assert fill(rows) == rows | {HOUR_NS: (5, 5, 5)}


def test_plain_counter():
    found = join(readings(100, 101, 101, 103.5), None, False)
    assert found.sums == [0, 1, 1, 3.5]
    assert not found.resets and not found.jumps
    assert (found.largest.before, found.largest.after) == (101, 103.5)


def test_replaced_meter():
    """The new one starts anywhere, its reading is no consumption."""
    for start in (0, 3, 5000):
        found = join(readings(8000, 8001, 8002, start, start + 1), None, False)
        assert found.sums[-1] == 3 + (start if start == 3 else 0)
        assert len(found.resets) == 1


def test_meter_per_day():
    values = [x * 0.5 for _ in range(4) for x in range(24)]
    found = join(readings(*values), None, False)
    assert doubts(readings(*values)) == []
    assert len(found.resets) == 3
    assert found.sums[-1] == pytest.approx(4 * 11.5)


@pytest.mark.parametrize("wrong", [[0], [0, 0, 0], [0.5, 0.2], [99999], [99999, 99999]])
def test_wrong_readings(wrong):
    values = readings(1000, 1001, 1002, *wrong, 1003, 1004)
    found = doubts(values)
    assert found == [Doubt(3, 3 + len(wrong))]
    kept = without(values, found)
    assert [x for _, x in kept] == [1000, 1001, 1002, 1003, 1004]
    assert join(kept, None, False).sums[-1] == 4


def test_two_wrong_readings():
    values = readings(1000, 1001, 0, 1002, 1003, 77777, 1004, 1005)
    assert doubts(values) == [Doubt(2, 3), Doubt(5, 6)]


def test_replaced_meter_is_not_wrong():
    assert doubts(readings(1000, 1001, 0, 1, 2, 3)) == []
    assert doubts(readings(0, 1, 2, 500, 501, 502)) == []


def test_small_dip():
    found = join(readings(100, 101, 100.9, 102), None, False)
    assert found.sums == pytest.approx([0, 1, 0.9, 2])
    assert not found.resets


def test_limit():
    found = join(readings(100, 101, 900, 901), 20, False)
    assert found.sums == [0, 1, 1, 2]
    assert [x.ts for x in found.jumps] == [2 * HOUR_NS]
    # After a pause much more is possible
    rows = [(0, 100.0), (50 * HOUR_NS, 900.0)]
    assert join(rows, 20, False).sums == [0, 800]


def test_balance_runs_in_both_directions():
    values = readings(*[50, 51, 50, 49, 48, 47] * 10)
    assert both_ways(values)
    assert join(values, None, True).sums[-1] == -3
    assert not both_ways(readings(*range(50), *range(50), 0))


def test_nothing():
    assert join([], None, False).sums == []
    assert doubts([]) == []
