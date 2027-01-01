"""Adding missing attributes, without Home Assistant and database."""

from influx_logger.fill import TOLERANCE_NS, Filler, field_names
from influx_logger.lineproto import Point
import pytest

SECOND = 10**9


async def stream(*batches):
    for batch in batches:
        yield list(batch)


def point(ts, **fields):
    return Point("m", {"domain": "sensor"}, {"value": 1.0} | fields, ts)


async def fill(points, batches, names=("a", "b"), types=None):
    filler = Filler(stream(*batches), field_names(names), types or {})
    await filler.load(points[-1].ts)
    return [filler.change(p) for p in points], filler


async def test_value_of_that_time():
    rows = [[(10, {"a": 1})], [(20, {"a": 2}), (30, {"a": 3})], [(90, {"a": 9})]]
    step = TOLERANCE_NS * 10
    rows = [[(ts * step, fields) for ts, fields in batch] for batch in rows]
    points = [point(ts * step) for ts in (5, 10, 15, 20, 29, 30, 80)]
    found, filler = await fill(points, rows)
    assert found[0] is None
    assert [p.fields["a"] for p in found[1:]] == [1, 1, 2, 2, 3, 3]
    assert all(p.fields["value"] == 1 for p in found[1:])
    assert filler.added == {"a": 6}


async def test_tolerance_is_shorter_than_a_step():
    """The point a millisecond before a change keeps the old attribute."""
    rows = [[(0, {"a": "old"}), (SECOND + 1000, {"a": "new"})]]
    found, _ = await fill([point(SECOND - 10**6), point(SECOND)], rows)
    assert [p.fields["a"] for p in found] == ["old", "new"]


async def test_nothing_is_overwritten_or_invented():
    rows = [[(0, {"a": 1, "value": 7, "logger_min": 0, "c": 3}), (50_000, {})]]
    points = [point(10, a=5.0), point(20), point(60_000)]
    found, _ = await fill(points, rows)
    # Not chosen: c. After the attribute was gone, its old value is not carried on.
    assert found[0] is None
    assert found[1].fields == {"value": 1.0, "a": 1.0}
    assert found[2] is None


async def test_types_of_the_target_count():
    types = {"a": "integer", "b": "string", "c": "boolean", "d": "float"}
    rows = [[(0, {"a": 2.0, "b": 1.5, "c": 1.0, "d": "x"}), (10_000, {"a": 2.5})]]
    found, _ = await fill([point(1), point(20_000)], rows, "all", types)
    assert found[0].fields == {"value": 1.0, "a": 2}
    assert found[0].int_fields == {"a"}
    assert found[1] is None


@pytest.mark.parametrize("name", ["a", "a_str", "a_"])
def test_names_of_the_fields(name):
    assert name in field_names(("a", "b"))
    assert "ab" not in field_names(("a", "b"))
    assert field_names("all") is None
