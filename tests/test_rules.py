"""Recording rules, times in seconds for readability."""

from influx_logger.lineproto import Point, to_line, without_field
from influx_logger.rules import (
    MILLISECOND,
    SECOND,
    EntityLogger,
    Rules,
    Sample,
    StateNumbers,
    build_tags,
    entity_kind,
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
                (time, value, "r") if "logger_repeated" in p.fields else (time, value)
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
    # The first value after the outage is written, the repetition starts there
    assert run.out == [(1, 5), (110, 5)]
    assert run.tick(169, 170).out[2:] == [(170, 5, "r")]


def test_same_value_after_outage_is_written_once():
    run = Run(min_delta=5).at(1, 10).at(2, "unavailable").at(3, "unknown")
    assert run.at(4, 11).at(5, 11).at(6, 12).out == [(1, 10), (4, 11)]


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
    run = Run(hold_min=10).at(0.5, 7).at(5, 8).at(3600, 9)
    before = (3600 * SECOND - MILLISECOND) / SECOND
    assert run.out == [(0.5, 7), (5, 8), (before, 8, "r"), (3600, 9)]


def before(second):
    return (second * SECOND - MILLISECOND) / SECOND


def test_states_always_get_a_step():
    """Between on and off there is no slope, also after a few seconds."""
    run = Run(hold_min=10).at(1, "off").at(5, "on").at(9, "off")
    assert run.out == [(1, 0), (before(5), 0, "r"), (5, 1), (before(9), 1, "r"), (9, 0)]
    # Switched off is switched off
    assert Run(hold_min=0).at(1, "off").at(5, "on").out == [(1, 0), (5, 1)]
    # A text without a number is not drawn as a line
    assert Run(hold_min=10).at(1, "abc").at(5, "def").out == [(1, "abc"), (5, "def")]


def test_changed_attribute_of_a_switch_is_no_step():
    run = Run(hold_min=10, attributes=["a"]).at(1, "on", a=1).at(5, "on", a=2)
    assert run.out == [(1, 1), (5, 1)]


def test_step_and_repetition_with_every_value():
    run = Run(mode="all", hold_min=10, repeat_min=20).at(0.5, 16).at(1800, 0)
    assert run.out == [(0.5, 16), (before(1800), 16, "r"), (1800, 0)]
    run.at(1810, 0).tick(3009, 3011)
    assert run.out[3:] == [(1810, 0), (3010, 0, "r")]
    # The same value received again needs no step
    assert Run(mode="all", hold_min=10).at(1, 5).at(3600, 5).out == [(1, 5), (3600, 5)]


def test_date_as_unix_time():
    def fields(state, **rules):
        logger = EntityLogger(E, E, Rules.merge(rules))
        return logger.preview(Sample(SECOND, state))

    text = "2026-12-31T17:00:00+00:00"
    assert fields(text) == {"state": text}
    assert fields(text, store="time") == {"state": text, "value": 1798736400000.0}
    assert fields("2026-12-31", store="time")["value"] % 60_000 == 0
    for other in ("idle", "2026-99-31", "12:30"):
        assert fields(other, store="time") == {"state": other}
    assert fields("20261231", store="time") == {"value": 20261231}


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
    assert point.fields == {
        "state": "heat",
        # Like HA: only a second "value" gets another name
        "value": 3.0,
        "current_temperature": 20.5,
    }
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
    assert point.fields["logger_changed_by"] == "automation.a"
    assert "logger_changed_by" not in logger.on_tick(61 * SECOND)[0].fields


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


def fields_of(state, rules=None, record=None, entity=E, **attributes):
    logger = EntityLogger(
        entity, entity, rules or Rules(), StateNumbers({} if record is None else record)
    )
    return logger.preview(Sample(1, state, attributes))


def test_attributes_like_home_assistant():
    fields = fields_of(
        "5",
        Rules(attributes="all"),
        volt="231 V",
        time=7,
        changed_by=4711,
        ok=True,
        many=[1, 2],
        value=3,
        version="1.2.3",
    )
    assert fields == {
        "value": 5.0,
        "volt": 231.0,
        "volt_str": "231 V",
        "time_": 7.0,
        "changed_by": 4711.0,
        "ok": 1.0,
        "many_str": "[1, 2]",
        "value_": 3.0,
        "version_str": "1.2.3",
    }


@pytest.mark.parametrize(
    ("store", "on", "number"),
    [
        ("auto", {"state": "on", "value": 1.0}, {"value": 5.5}),
        ("number", {"value": 1.0}, {"value": 5.5}),
        ("text", {"state": "on"}, {"state": "5.5"}),
        ("bool", {"value_bool": True}, {"value": 5.5}),
    ],
)
def test_store_as(store, on, number):
    assert fields_of("on", Rules(store=store)) == on
    assert fields_of("5.5", Rules(store=store)) == number
    # The default for on/off must not change numbers or texts
    default = Rules(store_switch=store)
    assert fields_of("on", default) == on
    assert fields_of("5.5", default) == {"value": 5.5}
    assert fields_of("abc", default) == {"state": "abc"}
    assert fields_of("on", Rules(store="auto", store_switch=store)) == {
        "state": "on",
        "value": 1.0,
    }


def test_true_false():
    assert fields_of("True") == {"state": "True", "value": 1.0}
    assert fields_of("false") == {"state": "false", "value": 0.0}


def test_switching_as_number_ignores_min_delta():
    run = Run(store="number", min_delta=5)
    run.at(1, "on").at(2, "off").at(3, 10).at(4, 12)
    assert run.out == [(1, 1), (2, 0), (3, 10)]


def test_numbers_for_texts():
    record = {}
    numbers = StateNumbers(record)
    # Without a fixed list nobody knows a good number, the user assigns it
    assert numbers.get("opening", "cover", {}) is None
    assert (numbers.known, numbers.everything) == ({}, {"opening": None})
    record["numbers"] = {"opening": 2, "closing": 7.5, "stopped": None}
    assert numbers.get("closing", "cover", {}) == 7.5
    assert numbers.get("open", "cover", {}) == 1
    assert numbers.get("stopped", "cover", {}) is None
    assert numbers.everything == record["numbers"]

    # A fixed list in its order, new entries never move the old ones
    record = {}
    numbers = StateNumbers(record)
    assert numbers.get("b", "sensor", {"options": ["a", "b"]}) == 1
    assert numbers.get("n", "sensor", {"options": ["n", "a", "b"]}) == 2
    assert record["numbers"] == {"a": 0, "b": 1, "n": 2}
    numbers = StateNumbers({})
    modes = {"operation_list": ["AUTO", "ECO", "ELEC"]}
    assert numbers.get("ECO", "water_heater", modes) == 1
    # Not in the list, and 0 is taken already
    assert numbers.get("off", "water_heater", modes) == 3


def test_known_words_get_one_and_zero():
    numbers = StateNumbers({})
    states = ("Aus", "Wärmepumpe", "An")
    assert [numbers.get(s, "sensor", {}) for s in states] == [0, None, 1]
    assert numbers.everything == {"Aus": 0, "An": 1, "Wärmepumpe": None}
    numbers = StateNumbers({})
    modes = {"hvac_modes": ["off", "heat", "auto"]}
    assert numbers.get("heat", "climate", modes) == 2
    assert numbers.known == {"off": 0, "heat": 2, "auto": 3}
    # Two words for the same are two different states
    options = {"options": ["closed", "off", "on"]}
    numbers = StateNumbers({})
    numbers.get("off", "sensor", options | {"options": ["zu", "aus", "an"]})
    numbers.get("zu", "sensor", {"options": ["zu", "aus", "an"]})
    assert numbers.known == {"zu": 0, "aus": 2, "an": 1}


def test_on_off_in_a_longer_list():
    options = ["mainsoff", "off", "on", "standby"]
    record = {}
    assert fields_of("off", record=record, options=options) == {
        "state": "off",
        "value": 0,
    }
    assert record["numbers"] == {"mainsoff": 2, "off": 0, "on": 1, "standby": 3}
    record["numbers"]["off"] = 5
    assert fields_of("off", record=record, options=options)["value"] == 5
    assert entity_kind("off", "sensor", {"options": options}) == "text"
    assert entity_kind("off", "sensor", {"options": ["on", "off"]}) == "pair"
    # Boolean stays boolean
    assert fields_of("on", Rules(store="bool"), record, options=options) == {
        "value_bool": True
    }


def test_free_text_is_not_remembered():
    record = {}
    numbers = StateNumbers(record)
    assert numbers.get("2026-12-30T10:00:00+00:00", "sensor", {}) is None
    assert numbers.get("x" * 41, "sensor", {}) is None
    assert numbers.get("Hallo", "input_text", {}) is None
    assert record == {}
    for i in range(50):
        assert numbers.get(f"Text {i}", "sensor", {}) is None
    assert len(record["seen"]) == 30
    # The user can still assign numbers
    record["numbers"] = {"Text 1": 5}
    assert numbers.get("Text 1", "sensor", {}) == 5


def test_changed_options_are_written_at_once():
    run = Run(repeat_min=1)
    run.at(1, "on")
    run.logger.configure(E, Rules(store="bool", repeat_min=1, hold_min=0))
    sample = Sample(SECOND, "on")
    points = run.logger.adopt(sample, 5 * SECOND)
    assert [(p.ts, p.fields) for p in points] == [(5 * SECOND, {"value_bool": True})]
    assert run.logger.adopt(sample, 6 * SECOND) == []


def test_clock_goes_back():
    run = Run()
    run.at(10_000, 1).tick(5).at(6, 2).at(7, 3)
    assert run.out == [(10_000, 1), (6, 2), (7, 3)]


def test_line_without_field():
    line = to_line(
        Point('a b"', {"t": 'x"y, z'}, {"value": 1.0, "s_str": 'a,b="c" d', "z": 2.0}, 5)
    )
    assert without_field(line, "other", "z") == line
    rest = without_field(line, 'a b"', "s_str")
    assert rest == to_line(Point('a b"', {"t": 'x"y, z'}, {"value": 1.0, "z": 2.0}, 5))
    assert without_field(rest, 'a b"', "z").endswith(" value=1.0 5")
    only = to_line(Point("a", {}, {"value": 1.0}, 5))
    assert without_field(only, "a", "value") is None
