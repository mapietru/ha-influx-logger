"""Values that are impossible are held back, everything else passes."""

from influx_logger.guard import HOLD_NS
from influx_logger.rules import SECOND, EntityLogger, Rules, Sample
import pytest

START = 1_700_000_000 * SECOND
COUNTER = {"state_class": "total_increasing"}
MEASURED = {"state_class": "measurement"}


def play(values, attributes=COUNTER, rules=None, ticks=True):
    """values: (second, state). Returns written (second, value) and dropped ones."""
    logger = EntityLogger("sensor.x", "sensor.x", rules or Rules(hold_min=None))
    points, clock = [], 0
    for second, state in values:
        while ticks and clock < second:
            points += logger.on_tick(START + clock * SECOND)
            clock += 1
        points += logger.on_sample(
            Sample(START + second * SECOND, str(state), attributes)
        )
    for later in range(clock, clock + 300) if ticks else ():
        points += logger.on_tick(START + later * SECOND)
    return (
        [((p.ts - START) // SECOND, p.fields["value"]) for p in points],
        [((d.ts - START) // SECOND, d.state, d.reason) for d in logger.guard.dropped],
    )


def test_short_zero_of_a_counter_is_dropped():
    written, dropped = play([(0, 412.3), (10, 0), (40, 412.4), (60, 412.5)])
    assert written == [(0, 412.3), (40, 412.4), (60, 412.5)]
    assert dropped == [(10, "0", "drop")]


def test_real_reset_is_written_with_its_time():
    written, dropped = play([(0, 5.2), (10, 0), (400, 0.1)])
    assert written == [(0, 5.2), (10, 0), (400, 0.1)]
    assert dropped == []


def test_reset_with_new_values_during_the_wait():
    written, dropped = play([(0, 5.2), (10, 0), (60, 0.1), (110, 0.2), (200, 0.3)])
    assert written == [(0, 5.2), (10, 0), (60, 0.1), (110, 0.2), (200, 0.3)]
    assert dropped == []


def test_without_ticks_the_next_value_confirms():
    """Filling a gap from the history: only the times of the samples count."""
    values = [(0, 5.2), (10, 0), (3600, 0.4)]
    assert play(values, ticks=False)[0] == [(0, 5.2), (10, 0), (3600, 0.4)]
    values = [(0, 5.2), (10, 0), (15, 5.3)]
    assert play(values, ticks=False) == ([(0, 5.2), (15, 5.3)], [(10, "0", "drop")])


def test_small_step_back_passes():
    assert play([(0, 412.31), (10, 412.30)]) == ([(0, 412.31), (10, 412.30)], [])


def test_unavailable_during_the_wait_keeps_the_order():
    values = [(0, 100), (10, 0), (12, "unavailable"), (400, 101)]
    written, dropped = play(values)
    assert written == [(0, 100), (400, 101)]
    assert dropped == [(10, "0", "drop")]
    # Back with the low value: it is real as soon as it stays
    values = [(0, 100), (10, 0), (12, "unavailable"), (300, 1), (500, 2)]
    written, dropped = play(values)
    assert written == [(0, 100), (10, 0), (300, 1), (500, 2)]
    assert dropped == []


@pytest.mark.parametrize(
    "values",
    [
        # Voltage of a PV string at dawn
        [
            (0, 0),
            (30, 312),
            (60, 0),
            (80, 305),
            (95, 0),
            (120, 318),
            (150, 0),
            (170, 322),
        ],
        # Setpoint of a heating that drops for some minutes
        [(0, 36), (600, 28), (780, 36), (1200, 5), (1230, 37)],
    ],
)
def test_measured_values_are_never_touched(values):
    written, dropped = play(values, MEASURED)
    assert written == values
    assert dropped == []
    # Without any class as well
    assert play(values, {}) == (values, [])
    assert play(values, {"state_class": "total"}) == (values, [])


def test_check_can_be_switched():
    values = [(0, 100), (10, 0), (20, 101)]
    assert play(values, rules=Rules(check="off", hold_min=None))[1] == []
    assert play(values, MEASURED, Rules(check="on", hold_min=None))[1] != []


def test_sudden_zero_and_jump_only_on_request():
    values = [(0, 21.5), (10, 0), (20, 21.6)]
    rules = Rules(zero=True, hold_min=None)
    assert play(values, MEASURED, rules)[1] == [(10, "0", "zero")]
    # Negative numbers and a slow way to 0 are fine
    values = [(0, -3), (10, -0.1), (20, 1)]
    assert play(values, MEASURED, rules) == (values, [])
    values = [(0, 6120.4), (10, 61204), (20, 6120.5), (30, 6121)]
    rules = Rules(max_jump=100, hold_min=None)
    written, dropped = play(values, COUNTER, rules)
    assert written == [(0, 6120.4), (20, 6120.5), (30, 6121)]
    assert dropped == [(10, "61204", "jump")]
    # A large step that stays is real
    assert play([(0, 10), (10, 500), (300, 501)], COUNTER, rules)[1] == []


def test_no_repetition_while_waiting():
    """The old value must not be written again behind the suspicious one."""
    logger = EntityLogger("sensor.x", "sensor.x", Rules(repeat_min=1, hold_min=None))
    logger.on_sample(Sample(START, "100", COUNTER))
    logger.on_sample(Sample(START + 50 * SECOND, "0", COUNTER))
    assert logger.on_tick(START + 70 * SECOND) == []
    points = logger.on_tick(START + 50 * SECOND + HOLD_NS)
    # Its original time, then the overdue repetition of the new value
    assert [p.fields["value"] for p in points] == [0, 0]
    assert points[0].ts == START + 50 * SECOND


def test_end_of_a_history():
    def pending():
        logger = EntityLogger("sensor.x", "sensor.x", Rules())
        logger.on_sample(Sample(START, "100", COUNTER))
        assert logger.on_sample(Sample(START + SECOND, "0", COUNTER)) == []
        return logger

    logger = pending()
    assert logger.settle("100.5") == []
    assert len(logger.guard.dropped) == 1
    logger = pending()
    assert [p.fields["value"] for p in logger.settle("0")] == [0]
    assert logger.guard.dropped == []


def test_many_waiting_values_are_not_kept_forever():
    logger = EntityLogger("sensor.x", "sensor.x", Rules())
    logger.on_sample(Sample(START, "100", COUNTER))
    points = []
    for i in range(1, 1100):
        points += logger.on_sample(Sample(START + i * 1_000_000, f"{i % 7}", COUNTER))
    assert len(points) > 900
