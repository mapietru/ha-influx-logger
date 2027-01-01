"""Steps for stored states, and times in which nothing was recorded."""

from influx_logger.lineproto import Point
from influx_logger.rules import MILLISECOND, SECOND
from influx_logger.steps import DAY, SLOT, Stepper, find_outages
import pytest

MINUTE = 60 * SECOND
T0 = 1_700_000_000 * SECOND // DAY * DAY


def point(at, _tags=None, **fields):
    return Point("m", _tags or {"entity_id": "x"}, fields, T0 + at)


def added(stepper, points):
    return [(p.ts - T0, p.fields) for p in stepper.add(points)]


def test_old_state_right_before_each_change():
    points = [
        point(0, state="Eco", value=1.0, temperature=50.0),
        point(5 * MINUTE, state="Eco", value=1.0, temperature=51.0),
        point(9 * MINUTE, state="Boost", value=2.0),
        # Only attributes, no state
        point(10 * MINUTE, temperature=52.0),
        point(12 * MINUTE, state="Eco", value=1.0),
    ]
    stepper = Stepper(0, [])
    mark = {"logger_repeated": True}
    assert added(stepper, points) == [
        (9 * MINUTE - MILLISECOND, {"state": "Eco", "value": 1.0} | mark),
        (12 * MINUTE - MILLISECOND, {"state": "Boost", "value": 2.0} | mark),
    ]
    assert (stepper.before, stepper.steps, stepper.repeated) == (5, 2, 0)


@pytest.mark.parametrize("seconds", [0, 300])
def test_second_run_adds_nothing(seconds):
    points = [point(i * 17 * MINUTE, value=float(i % 2)) for i in range(20)]
    new = list(Stepper(seconds, []).add(points))
    assert new
    everything = sorted([*points, *new], key=lambda p: p.ts)
    assert added(Stepper(seconds, []), everything) == []


def test_portions_make_no_difference():
    points = [point(i * 7 * MINUTE, value=float(i // 3 % 2)) for i in range(50)]
    whole = added(Stepper(300, []), points)
    stepper = Stepper(300, [])
    parts = [x for i in range(0, 50, 7) for x in added(stepper, points[i : i + 7])]
    assert parts == whole


def test_repeated_values():
    points = [point(0, value=1.0), point(25 * MINUTE, value=1.0),
              point(35 * MINUTE, value=0.0)]  # fmt: skip
    found = added(Stepper(600, []), points)
    assert [(at // MILLISECOND, f["value"]) for at, f in found] == [
        (600_000, 1.0),
        (1_200_000, 1.0),
        # Right before the change there is only one value
        (35 * 60_000 - 1, 1.0),
    ]


def test_integers_keep_their_type_and_tags():
    first = Point("m", {"a": "1"}, {"value": 1, "n": 3}, T0, frozenset({"value", "n"}))
    second = Point("m", {"a": "2"}, {"value": 2}, T0 + MINUTE, frozenset({"value"}))
    (found,) = Stepper(0, []).add([first, second])
    assert (found.tags, found.int_fields) == ({"a": "1"}, {"value"})


def test_nothing_during_an_outage():
    """The state is known until the outage, what came then is not."""
    outage = (T0 + 30 * MINUTE, T0 + 90 * MINUTE)
    points = [point(0, value=1.0), point(100 * MINUTE, value=0.0),
              point(130 * MINUTE, value=1.0)]  # fmt: skip
    stepper = Stepper(600, [outage])
    times = [at / MINUTE for at, _ in added(stepper, points)]
    assert times[:3] == [10, 20, 110]
    assert (stepper.steps, stepper.unknown) == (1, 1)


def test_changes_without_time_between_them():
    points = [point(0, value=1.0), point(MILLISECOND, value=0.0)]
    assert added(Stepper(0, []), points) == []


class Database:
    """Times of numbers per measurement."""

    def __init__(self, **series):
        self.series = series

    async def occupied(self, names, start, end, seconds):
        size = seconds * SECOND
        return {
            name: found
            for name in names
            if (
                found := sorted(
                    {t // size * size for t in self.series[name] if start <= t <= end}
                )
            )
        }


def every(seconds, start, end, *pauses):
    return [
        t
        for t in range(start, end, seconds * SECOND)
        if not any(a <= t < b for a, b in pauses)
    ]


async def outages(**series):
    found = await find_outages(Database(**series), [*series], T0, T0 + 20 * DAY)
    if found is None:
        return None
    return [((a - T0) / MINUTE, (b - T0) / MINUTE) for a, b in found]


async def test_outage_of_everything():
    end, hour = T0 + 20 * DAY, 60 * MINUTE
    off = (T0 + 5 * DAY + hour, T0 + 5 * DAY + 3 * hour)
    asleep = (T0 + 7 * DAY, T0 + 7 * DAY + 8 * hour)
    # A short restart is no outage
    short = (T0 + 9 * DAY, T0 + 9 * DAY + 20 * MINUTE)
    found = await outages(
        meter=every(60, T0, end, off, asleep, short),
        other=every(200, T0, end, off, short),
    )
    assert found == [(5 * 1440 + 60, 5 * 1440 + 180)]


async def test_regular_series_ended_years_ago():
    """Another one takes over, also a long pause of it is none of the others."""
    off = (T0 + 12 * DAY, T0 + 15 * DAY)
    found = await outages(
        old=every(60, T0, T0 + 8 * DAY), new=every(SLOT, T0 + 7 * DAY, T0 + 20 * DAY, off)
    )
    assert found == [(12 * 1440, 15 * 1440)]


async def test_nothing_regular():
    """A quiet database says nothing about outages."""
    assert await outages(door=every(7200, T0, T0 + 20 * DAY)) is None
