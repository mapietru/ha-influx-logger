"""Recording rules of a single entity.

Pure logic without I/O. Times are integer nanoseconds. A sample comes in, the
points that have to be written come out.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
import math
import re
from typing import Any

from .lineproto import FieldValue, Point, single_line

SECOND = 1_000_000_000
MILLISECOND = 1_000_000

MODE_CHANGES = "changes"
MODE_ALL = "all"

FIELD_VALUE = "value"
FIELD_STATE = "state"
FIELD_CHANGED_BY = "changed_by"
FIELD_REPEATED = "repeated"
FIELD_CORRECTED = "corrected"
RESERVED = {
    FIELD_VALUE,
    FIELD_STATE,
    FIELD_CHANGED_BY,
    FIELD_REPEATED,
    FIELD_CORRECTED,
    "time",
}

NO_VALUE_STATES = {"", "unknown", "unavailable"}
TAG_ATTRIBUTES = ("friendly_name", "device_name")

# Same mapping as homeassistant.helpers.state.state_as_number
STATE_NUMBERS = {
    "on": 1.0,
    "locked": 1.0,
    "above_horizon": 1.0,
    "open": 1.0,
    "home": 1.0,
    "off": 0.0,
    "unlocked": 0.0,
    "below_horizon": 0.0,
    "closed": 0.0,
    "not_home": 0.0,
}
STATE_PAIRS = (
    ("on", "off"),
    ("locked", "unlocked"),
    ("above_horizon", "below_horizon"),
    ("open", "closed"),
    ("home", "not_home"),
)

_ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


@dataclass(frozen=True, slots=True)
class Rules:
    """Effective options of an entity, None or 0 switches a rule off."""

    mode: str = MODE_CHANGES
    repeat_min: float | None = None
    min_delta: float | None = None
    block_s: float | None = None
    min_value: float | None = None
    max_value: float | None = None
    decimals: int | None = None
    # List of attribute names or "all"
    attributes: tuple[str, ...] | str = ()
    # After this quiet time the old value is written again right before a change
    hold_min: float | None = 10

    @classmethod
    def merge(cls, *layers: dict[str, Any]) -> Rules:
        """Later layers win, None means "not set here"."""
        merged = asdict(cls())
        for layer in layers:
            for item in fields(cls):
                if (value := layer.get(item.name)) is not None:
                    merged[item.name] = value
        if not isinstance(merged["attributes"], str):
            merged["attributes"] = tuple(merged["attributes"])
        return cls(**merged)


@dataclass(slots=True)
class Sample:
    """State of an entity at one moment."""

    ts: int
    state: str
    attributes: dict[str, Any] = field(default_factory=dict)
    changed_by: str | None = None


def parse_state(state: str) -> dict[str, FieldValue]:
    """Convert a state like HA's own integration: value, state or both."""
    try:
        number = float(state)
    except ValueError:
        if state in STATE_NUMBERS:
            return {FIELD_STATE: state, FIELD_VALUE: STATE_NUMBERS[state]}
        return {FIELD_STATE: single_line(state)}
    return {FIELD_VALUE: number} if math.isfinite(number) else {}


def attribute_fields(
    attributes: dict[str, Any], selected: tuple[str, ...] | str
) -> dict[str, FieldValue]:
    """Convert the selected attributes, field names as in HA's integration."""
    result: dict[str, FieldValue] = {}
    for key, value in attributes.items():
        if key in TAG_ATTRIBUTES or value is None:
            continue
        if selected != "all" and key not in selected:
            continue
        name = f"{key}_" if key in RESERVED else key
        try:
            number = float(value)
        except (TypeError, ValueError):
            result[f"{name}_str"] = single_line(str(value))
        else:
            if math.isfinite(number):
                result[name] = number
    return result


def build_tags(
    entity_id: str, measurement: str, attributes: dict[str, Any]
) -> dict[str, str]:
    """Tags as written by HA's integration.

    With the old entity id as alias the tags keep the old id too, otherwise the
    curve would be split into two series.
    """
    source = measurement if _ENTITY_ID.match(measurement) else entity_id
    domain, _, object_id = source.partition(".")
    tags = {"domain": domain, "entity_id": object_id}
    for key in TAG_ATTRIBUTES:
        if (value := attributes.get(key)) not in (None, ""):
            tags[key] = single_line(str(value))
    return tags


@dataclass(slots=True)
class _Reading:
    ts: int
    fields: dict[str, FieldValue]
    tags: dict[str, str]
    changed_by: str | None = None


class EntityLogger:
    """Applies the rules to the samples of one entity."""

    def __init__(self, entity_id: str, measurement: str, rules: Rules) -> None:
        self.entity_id = entity_id
        self.measurement = measurement
        self.rules = rules
        # Last written point, its time also drives repetition and block time
        self.last: _Reading | None = None
        # Latest valid reading, written or not
        self.current: _Reading | None = None
        # Latest reading that was skipped by block time or minimum difference
        self.skipped: _Reading | None = None
        self.skipped_by_block = False
        # No valid value at the moment (unavailable, out of range)
        self.paused = True
        self.last_change_ts: int | None = None
        self.seen_ts = 0
        self.rejected = 0

    def configure(self, measurement: str, rules: Rules) -> None:
        """Change options at runtime, the recording goes on."""
        self.measurement = measurement
        self.rules = rules

    def clone(self) -> EntityLogger:
        """Independent copy, used to fill gaps from the HA history."""
        other = EntityLogger(self.entity_id, self.measurement, self.rules)
        other.last = replace(self.last) if self.last else None
        other.current = replace(self.current) if self.current else None
        other.last_change_ts = self.last_change_ts
        other.seen_ts = self.seen_ts
        return other

    def _read(self, sample: Sample) -> _Reading | None:
        if sample.state in NO_VALUE_STATES:
            return None
        values = parse_state(sample.state)
        if not values:
            return None
        number = values.get(FIELD_VALUE)
        if number is not None and FIELD_STATE not in values:
            low, high = self.rules.min_value, self.rules.max_value
            if (low is not None and number < low) or (high is not None and number > high):
                self.rejected += 1
                return None
            if self.rules.decimals is not None:
                values[FIELD_VALUE] = round(number, self.rules.decimals)
        values.update(attribute_fields(sample.attributes, self.rules.attributes))
        tags = build_tags(self.entity_id, self.measurement, sample.attributes)
        return _Reading(sample.ts, values, tags, sample.changed_by)

    def prime(self, sample: Sample) -> None:
        """Take over the present state without writing it."""
        self.seen_ts = max(self.seen_ts, sample.ts)
        reading = self._read(sample)
        self.paused = reading is None
        if reading:
            self.current = self.last = reading
            self.last_change_ts = reading.ts

    def start(self, sample: Sample, now: int) -> list[Point]:
        """Recording was just switched on: write the present value at once."""
        self.seen_ts = max(self.seen_ts, sample.ts)
        reading = self._read(sample)
        self.paused = reading is None
        if not reading:
            return []
        self.last_change_ts = reading.ts
        self.current = reading
        return [self._write(replace(reading, ts=now, changed_by=None))]

    def on_sample(self, sample: Sample) -> list[Point]:
        """Process a changed or repeated state, oldest first."""
        if sample.ts <= self.seen_ts:
            return []
        points = self._flush_blocked(sample.ts)
        self.seen_ts = sample.ts
        reading = self._read(sample)
        was_paused, self.paused = self.paused, reading is None
        if reading is None:
            return points
        previous = self.current
        self.current = reading
        if previous is None or previous.fields != reading.fields:
            self.last_change_ts = reading.ts

        last = self.last
        if last is None:
            return [*points, self._write(reading)]
        if self.rules.mode == MODE_CHANGES:
            if reading.fields == last.fields and self.skipped is None:
                return points
            if self._below_delta(reading, last):
                self.skipped, self.skipped_by_block = reading, False
                return points
        if self.rules.block_s and sample.ts - last.ts < self.rules.block_s * SECOND:
            self.skipped, self.skipped_by_block = reading, True
            return points
        if (
            self.rules.mode == MODE_CHANGES
            and reading.fields == last.fields
            and (self.skipped is None or self.skipped.fields == last.fields)
        ):
            self.skipped = None
            return points
        points += self._hold(reading, previous, was_paused)
        points.append(self._write(reading))
        return points

    def on_tick(self, now: int) -> list[Point]:
        """Regular call: trailing value of a block time and repetition."""
        points = self._flush_blocked(now)
        if (
            self.rules.mode != MODE_CHANGES
            or not self.rules.repeat_min
            or self.paused
            or self.current is None
            or self.last is None
        ):
            return points
        interval = int(self.rules.repeat_min * 60 * SECOND)
        due = self.last.ts + interval
        if now < due:
            return points
        # Keep an exact rhythm unless the app was late (start, standby)
        ts = due if now - due < 5 * SECOND else now
        # A repeated point must never replace or precede a real one
        ts = max(ts, self.current.ts + MILLISECOND)
        reading = replace(self.current, ts=ts, changed_by=None)
        return [*points, self._write(reading, repeated=True)]

    def _below_delta(self, reading: _Reading, last: _Reading) -> bool:
        if not self.rules.min_delta:
            return False
        new, old = dict(reading.fields), dict(last.fields)
        a, b = new.pop(FIELD_VALUE, None), old.pop(FIELD_VALUE, None)
        if a is None or b is None or new != old or FIELD_STATE in new:
            return False
        # The tolerance hides float noise such as 0.30000000000000004
        return abs(a - b) < self.rules.min_delta - 1e-9

    def _flush_blocked(self, now: int) -> list[Point]:
        """Write the last value of a block time once it is over.

        Without this the database would keep a value that is no longer true.
        """
        if self.skipped is None or not self.skipped_by_block or self.last is None:
            return []
        if now - self.last.ts < (self.rules.block_s or 0) * SECOND:
            return []
        skipped = self.skipped
        if self.rules.mode == MODE_CHANGES and (
            skipped.fields == self.last.fields or self._below_delta(skipped, self.last)
        ):
            self.skipped = None
            return []
        return [self._write(skipped)]

    def _hold(
        self, reading: _Reading, previous: _Reading | None, was_paused: bool
    ) -> list[Point]:
        """Points before a change, so that charts show a step and no slope."""
        points = []
        base = self.last
        if (
            self.skipped is not None
            and self.skipped.ts > base.ts
            and self.rules.mode == MODE_CHANGES
            and not self.rules.block_s
        ):
            base = self.skipped
            points.append(self._point(base))
        hold = self.rules.hold_min
        if (
            self.rules.mode == MODE_CHANGES
            and hold
            and not was_paused
            and previous is not None
            and reading.ts - base.ts >= hold * 60 * SECOND
        ):
            held = replace(previous, ts=reading.ts - MILLISECOND, changed_by=None)
            points.append(self._point(held, repeated=True))
        return points

    def _point(self, reading: _Reading, repeated: bool = False) -> Point:
        values = dict(reading.fields)
        if repeated:
            values[FIELD_REPEATED] = True
        if reading.changed_by:
            values[FIELD_CHANGED_BY] = reading.changed_by
        return Point(self.measurement, reading.tags, values, reading.ts)

    def _write(self, reading: _Reading, repeated: bool = False) -> Point:
        self.last = reading
        self.skipped = None
        return self._point(reading, repeated)
