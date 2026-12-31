"""Hourly extremes that are remembered for long charts, and the comparison."""

import random
import time

from influx_logger.care import best_fit
from influx_logger.overview import BLOCK, HOUR, Overview, merge
import pytest

from influx_logger import overview as module

NOW = time.time_ns() // HOUR * HOUR


class Database:
    """Answers like InfluxDB and remembers what was asked."""

    def __init__(self, days=200):
        self.data = {
            NOW - i * HOUR: (NOW - i * HOUR, float(i % 7), float(i % 7 + 1), 3600)
            for i in range(1, days * 24)
        }
        self.asked = []

    async def read(self, start, end):
        self.asked.append((start, end))
        return [row for ts, row in sorted(self.data.items()) if start <= ts <= end]


async def hours(cache, database, days=150, name="a"):
    span = (NOW - days * 24 * HOUR, NOW)
    found = await cache.hours("db", name, "value", span, database.read)
    wanted = [row for ts, row in sorted(database.data.items()) if span[0] <= ts < NOW]
    assert found == wanted
    return found


@pytest.mark.asyncio
async def test_finished_months_are_read_once(tmp_path):
    cache, database = Overview(tmp_path), Database()
    await hours(cache, database)
    assert len(database.asked) == 1
    await hours(cache, database)
    # Only what can still change is read again, not more than two months
    start, end = database.asked.pop()
    assert end - start < 2 * BLOCK
    # Also after a restart
    database.asked.clear()
    await hours(Overview(tmp_path), database)
    assert sum(end - start for start, end in database.asked) < 2 * BLOCK


@pytest.mark.asyncio
async def test_a_change_is_seen_at_once(tmp_path):
    cache, database = Overview(tmp_path), Database()
    await hours(cache, database)
    at = NOW - 100 * 24 * HOUR
    cache.touch("a", at, at)
    await hours(cache, database)
    # Read in the middle of a job: not remembered, the change may come later
    database.data[at] = (at, -5000.0, 1.0, 3600)
    await hours(cache, database)
    cache.settle()
    await hours(cache, database)
    # Without the memory as well
    cache.touch("a", 0, 2**62)
    database.data.pop(at)
    cache.settle()
    await hours(Overview(tmp_path), database)
    # Other series are not concerned
    await hours(cache, database, name="b")
    database.asked.clear()
    cache.touch("a", 0, 2**62)
    await hours(cache, database, name="b")
    assert sum(end - start for start, end in database.asked) < 2 * BLOCK


@pytest.mark.asyncio
async def test_old_blocks_are_checked_again(tmp_path, monkeypatch):
    cache, database = Overview(tmp_path), Database()
    await hours(cache, database)
    # Somebody else writes into the same series
    at = NOW - 100 * 24 * HOUR
    database.data[at] = (at, -7.0, 1.0, 3600)
    monkeypatch.setattr(module, "REFRESH_SECONDS", -1)
    span = (NOW - 150 * 24 * HOUR, NOW)
    await cache.hours("db", "a", "value", span, database.read)
    while cache._tasks:
        await module.asyncio.sleep(0.01)
    await hours(cache, database)
    await cache.close()


@pytest.mark.asyncio
async def test_few_values_are_not_remembered(tmp_path):
    cache, database = Overview(tmp_path), Database()
    database.data = {ts: (*row[:3], 2) for ts, row in database.data.items()}
    await hours(cache, database)
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_damaged_file_is_ignored(tmp_path):
    database = Database()
    await hours(Overview(tmp_path), database)
    (path,) = tmp_path.iterdir()
    path.write_bytes(path.read_bytes()[:500])
    await hours(Overview(tmp_path), database)


def test_merge_keeps_extremes():
    rows = [(i * HOUR, float(-i), float(i), 2) for i in range(5)]
    assert merge(rows, 2 * HOUR) == [
        (0, -1.0, 1.0, 4),
        (2 * HOUR, -3.0, 3.0, 4),
        (4 * HOUR, -4.0, 4.0, 2),
    ]


@pytest.mark.parametrize(
    ("factor", "offset", "found"),
    [
        (1000, 0, (1000, 0)),
        (0.001, 0, (0.001, 0)),
        (1, 1.5, (1, 1.5)),
        (1.8, 32, (1.8, 32)),
        (1.037, 0, (1.037, 0)),
    ],
)
def test_factor_and_offset_that_fit(factor, offset, found):
    chance = random.Random(1)
    values = [chance.uniform(5, 25) for _ in range(300)]
    pairs = [(x * factor + offset, x) for x in values]
    fit = best_fit(pairs)
    assert (fit["factor"], fit["offset"]) == pytest.approx(found, rel=0.002, abs=0.002)
    # Also with a little noise
    noisy = [(a * chance.uniform(0.999, 1.001), b) for a, b in pairs]
    fit = best_fit(noisy)
    assert fit["factor"] == pytest.approx(factor, rel=0.02)


def test_no_factor_without_a_reason():
    chance = random.Random(2)
    values = [chance.uniform(5, 25) for _ in range(300)]
    assert best_fit([(x, x) for x in values]) is None
    assert best_fit([(x, chance.uniform(5, 25)) for x in values]) is None
    assert best_fit([(5.0, 5.0)] * 50) is None
    assert best_fit([(5.0, 7.0)] * 3) is None
