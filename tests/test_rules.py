"""Recording rules, times in seconds for readability."""

from influx_logger.lineproto import Point, to_line
from influx_logger.rules import (
    MILLISECOND,
    SECOND,
    EntityLogger,
    Rules,
    Sample,
    build_tags,
)
import pytest

E = "sensor.test"


class Run:
    """Feeds a logger and collects (time, value, flags)."""

    def __init__(self, **rules):
        rules.setdefault("hold_min", 0)
        self.logger = EntityLogger(E, E, Rules.merge(rules))
        self.out = []

    def _add(self, points):
        for p in points:
            value = p.fields.get("value", p.fields.get("state"))
            time = p.ts / SECOND
            self.out.append(
                (time, value, "r") if "repeated" in p.fields else (time, value)
            )

    def at(self, time, state, **attributes):
        self._add(
            self.logger.on_sample(Sample(int(time * SECOND), str(state), attributes))
        )
        return self

    def tick(self, *times):
        for time in times:
            self._add(self.logger.on_tick(int(time * SECOND)))
        return self


def test_changes_only():
    run = Run().at(1, 5).at(2, 5).at(3, 6).at(4, "6.0").at(5, 5)
    assert run.out == [(1, 5), (3, 6), (5, 5)]


def test_every_value():
    assert Run(mode="all").at(1, 5).at(2, 5).out == [(1, 5), (2, 5)]


def test_same_or_older_time_is_ignored():
    assert Run(mode="all").at(2, 5).at(2, 6).at(1, 7).out == [(2, 5)]


def test_repeat_keeps_rhythm_and_restarts_after_change():
    run = Run(repeat_min=1).at(0.5, 5).tick(*range(1, 130))
    assert run.out == [(0.5, 5), (60.5, 5, "r"), (120.5, 5, "r")]
    run.at(130, 6).tick(*range(131, 192))
    assert run.out[3:] == [(130, 6), (190, 6, "r")]


def test_repeat_after_standstill_uses_present_time():
    run = Run(repeat_min=1).at(1, 5).tick(1000)
    assert run.out[1:] == [(1000, 5, "r")]


def test_repeat_pauses_without_value():
    run = Run(repeat_min=1).at(1, 5).at(2, "unavailable").tick(100).at(110, 5).tick(111)
    assert run.out == [(1, 5), (111, 5, "r")]


def test_repeat_right_after_switching_on():
    run = Run(repeat_min=1)
    run._add(run.logger.start(Sample(SECOND, "5"), 100 * SECOND))
    run.tick(120, 160)
    assert run.out == [(100, 5), (160, 5, "r")]


def test_repeat_off():
    assert Run(repeat_min=0).at(1, 5).tick(10_000).out == [(1, 5)]


@pytest.mark.parametrize("state", ["unknown", "unavailable", "", "nan", "inf"])
def test_no_value(state):
    assert Run().at(1, state).out == []


def test_min_delta_writes_skipped_value_before_change():
    run = Run(min_delta=5).at(1, 7).at(2, 8).at(3, 6).at(4, 9).at(5, 200)
    assert run.out == [(1, 7), (4, 9), (5, 200)]


def test_min_delta_has_no_float_noise():
    assert len(Run(min_delta=0.1).at(1, 0.1).at(2, 0.2).at(3, 0.3).at(4, 0.4).out) == 4


def test_min_delta_repeats_present_value():
    run = Run(min_delta=5, repeat_min=1).at(1, 7).at(2, 8).tick(61)
    assert run.out == [(1, 7), (61, 8, "r")]


def test_min_delta_slow_drift_is_not_lost():
    run = Run(min_delta=5)
    for i in range(12):
        run.at(i + 1, i)
    assert (6, 5) in run.out
    assert (11, 10) in run.out


def test_min_delta_does_not_hide_switching():
    assert Run(min_delta=5).at(1, "on").at(2, "off").out == [(1, 1), (2, 0)]


def test_block_time_writes_last_value_afterwards():
    run = Run(block_s=10).at(1, 0).at(2, 5).at(3, 0.5).tick(5, 10, 11, 12)
    assert run.out == [(1, 0), (3, 0.5)]


def test_block_time_without_effective_change():
    assert Run(block_s=10).at(1, "on").at(2, "off").at(3, "on").tick(20).out == [(1, 1)]


def test_block_time_limits_amount():
    run = Run(mode="all", block_s=10)
    for i in range(1, 101):
        run.at(i, i).tick(i + 0.5)
    assert 9 <= len(run.out) <= 11


def test_limits_and_rounding():
    run = Run(min_value=-40, max_value=60, decimals=1).at(1, 3.44).at(2, 85).at(3, 3.41)
    assert run.out == [(1, 3.4)]
    assert run.logger.rejected == 1


def test_out_of_range_pauses_repetition():
    assert Run(max_value=60, repeat_min=1).at(1, 3).at(2, 85).tick(100).out == [(1, 3)]


def test_hold_writes_old_value_right_before_change():
    run = Run(hold_min=10).at(0.5, "off").at(5, "on").at(3600, "off")
    before = (3600 * SECOND - MILLISECOND) / SECOND
    assert run.out == [(0.5, 0), (5, 1), (before, 1, "r"), (3600, 0)]


def test_hold_not_after_unavailable():
    run = Run(hold_min=10).at(1, 1).at(2, "unavailable").at(3600, 2)
    assert run.out == [(1, 1), (3600, 2)]


def test_hold_uses_skipped_value():
    run = Run(hold_min=10, min_delta=5).at(1, 7).at(2, 8).at(3600, 50)
    assert [x[1] for x in run.out] == [7, 8, 8, 50]


def test_state_and_value():
    logger = EntityLogger(E, E, Rules())
    fields = [
        logger.on_sample(Sample(i + 1, s))[0].fields for i, s in enumerate(["on", "abc"])
    ]
    assert fields == [{"state": "on", "value": 1.0}, {"state": "abc"}]


def test_attributes():
    attributes = {
        "current_temperature": 20.5,
        "hvac_action": "heating",
        "value": 3,
        "friendly_name": "T",
        "x": None,
    }
    logger = EntityLogger(E, E, Rules(attributes=("current_temperature", "value")))
    point = logger.on_sample(Sample(1, "heat", attributes))[0]
    assert point.fields == {"state": "heat", "current_temperature": 20.5, "value_": 3.0}
    assert logger.on_sample(Sample(2, "heat", attributes | {"hvac_action": "idle"})) == []
    changed = logger.on_sample(
        Sample(3, "heat", attributes | {"current_temperature": 21})
    )
    assert changed[0].fields["current_temperature"] == 21
    logger = EntityLogger(E, E, Rules(attributes="all"))
    fields = logger.on_sample(Sample(1, "heat", attributes))[0].fields
    assert fields["hvac_action_str"] == "heating"


def test_changed_by_only_at_the_change():
    logger = EntityLogger(E, E, Rules(repeat_min=1))
    point = logger.on_sample(Sample(SECOND, "on", {}, "automation.a"))[0]
    assert point.fields["changed_by"] == "automation.a"
    assert "changed_by" not in logger.on_tick(61 * SECOND)[0].fields


def test_tags_with_alias():
    attributes = {"friendly_name": "Neu", "device_name": ""}
    assert build_tags("sensor.new", "sensor.old", attributes) == {
        "domain": "sensor",
        "entity_id": "old",
        "friendly_name": "Neu",
    }
    assert build_tags("sensor.new", "Strom", {})["entity_id"] == "new"


def test_merge_levels():
    rules = Rules.merge({"repeat_min": 10, "block_s": 5}, {"repeat_min": 0})
    assert (rules.repeat_min, rules.block_s, rules.mode) == (0, 5, "changes")


def test_line_protocol():
    point = Point(
        "a b,c",
        {"friendly_name": "Küche, oben=1", "empty": "", "back": "x\\"},
        {"value": 1.5, "n": 3, "ok": True, "t": 'a "b"\\\nc'},
        5,
        frozenset({"n"}),
    )
    assert to_line(point) == (
        "a\\ b\\,c,back=x\\\\ ,friendly_name=Küche\\,\\ oben\\=1"
        ' value=1.5,n=3i,ok=true,t="a \\"b\\"\\\\ c" 5'
    )
