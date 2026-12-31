"""Recording rules of a single entity.

Pure logic without I/O. Times are integer nanoseconds. A sample comes in, the
points that have to be written come out.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime
import math
import re
from typing import Any

from .guard import CHECK_COUNTER, Guard
from .lineproto import FieldValue, Point, single_line

SECOND = 1_000_000_000
MILLISECOND = 1_000_000

MODE_CHANGES = "changes"
MODE_ALL = "all"

FIELD_VALUE = "value"
FIELD_STATE = "state"
# "value" is a number in every existing database, InfluxDB refuses true/false there
FIELD_BOOL = "value_bool"
# The prefix keeps them apart from attributes, "changed_by" exists on locks
FIELD_CHANGED_BY = "logger_changed_by"
FIELD_REPEATED = "logger_repeated"
FIELD_CORRECTED = "logger_corrected"
# Extremes of a condensed value
FIELD_MIN = "logger_min"
FIELD_MAX = "logger_max"

# How a state is stored
STORE_AUTO = "auto"
STORE_NUMBER = "number"
STORE_TEXT = "text"
STORE_BOOL = "bool"
# A date as text, and as Unix time in milliseconds for Grafana
STORE_TIME = "time"
STORES = (STORE_AUTO, STORE_NUMBER, STORE_TEXT, STORE_BOOL, STORE_TIME)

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
    # HA stores only the text of these two
    "true": 1.0,
    "false": 0.0,
}
STATE_PAIRS = (
    ("on", "off"),
    ("locked", "unlocked"),
    ("above_horizon", "below_horizon"),
    ("open", "closed"),
    ("home", "not_home"),
    ("true", "false"),
)

# Same meaning in other words. HA writes no number for them, so they are only a
# proposal that the user can change.
WORD_NUMBERS = {
    "on": 1, "an": 1, "ein": 1, "yes": 1, "ja": 1, "true": 1, "wahr": 1,
    "open": 1, "offen": 1, "geöffnet": 1, "auf": 1, "active": 1, "aktiv": 1,
    "enabled": 1, "aktiviert": 1, "eingeschaltet": 1, "anwesend": 1,
    "off": 0, "aus": 0, "no": 0, "nein": 0, "false": 0, "falsch": 0,
    "closed": 0, "zu": 0, "geschlossen": 0, "inactive": 0, "inaktiv": 0,
    "disabled": 0, "deaktiviert": 0, "ausgeschaltet": 0, "abwesend": 0,
}  # fmt: skip
# Where an entity lists its possible states
STATE_LISTS = {"climate": "hvac_modes", "water_heater": "operation_list"}
# Never more than two states
TWO_STATE_DOMAINS = {
    "automation", "binary_sensor", "fan", "humidifier", "input_boolean", "light",
    "remote", "schedule", "script", "siren", "sun", "switch", "update",
}  # fmt: skip

# So many texts without a number are remembered for the settings
SEEN_LIMIT = 30
OPTIONS_LIMIT = 100
TEXT_LENGTH = 40
# Never a small set of states
FREE_TEXT_DOMAINS = {
    "ai_task", "button", "conversation", "date", "datetime", "event", "image",
    "input_button", "input_datetime", "input_text", "notify", "scene", "stt",
    "text", "time", "tts",
}  # fmt: skip
_DATE = re.compile(r"^\d{4}-\d\d-\d\d")
_LOOKS_LIKE_TIME = re.compile(r"^\d{4}-\d\d-\d\d|^\d{1,2}:\d\d")
# Same expressions as HA's integration, "231 V" is stored as text and number
_DIGIT_TAIL = re.compile(r"^[^\.]*\d+\.?\d+[^\.]*$")
_DECIMAL = re.compile(r"[^\d.]+")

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
    # How states are stored, None: automatic, for on/off as in store_switch
    store: str | None = None
    store_switch: str = STORE_AUTO
    # Hold back impossible values: drops of counters, a sudden 0, large jumps
    check: str = CHECK_COUNTER
    zero: bool = False
    max_jump: float | None = None
    # Report the entity if nothing arrives for so many hours
    silent_h: float | None = None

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


def pair_number(state: str) -> float | None:
    """1 or 0 for states such as on/off, also for texts such as "True"."""
    if (number := STATE_NUMBERS.get(state)) is not None:
        return number
    if state.lower() in ("on", "off", "true", "false"):
        return STATE_NUMBERS[state.lower()]
    return None


def state_kind(state: str) -> str:
    """What a state is: "number", "pair" (two states) or "text"."""
    try:
        float(state)
    except ValueError:
        return "text" if pair_number(state) is None else "pair"
    return "number"


def _word_number(text: str) -> float | None:
    """1 or 0 for every known word."""
    number = pair_number(text)
    return WORD_NUMBERS.get(text.strip().lower()) if number is None else number


def _fixed_states(domain: str, attributes: dict[str, Any]) -> list[str]:
    """All possible states if the entity names them."""
    names = attributes.get(STATE_LISTS.get(domain, "options"))
    if not isinstance(names, list) or len(names) > OPTIONS_LIMIT:
        return []
    return [single_line(str(name)) for name in names]


def entity_kind(state: str, domain: str, attributes: dict[str, Any]) -> str:
    """Like state_kind, "text" also for on/off as part of a longer list."""
    kind = state_kind(state)
    names = _fixed_states(domain, attributes)
    if kind == "pair" and any(pair_number(name) is None for name in names):
        return "text"
    return kind


class StateNumbers:
    """Fixed numbers for the texts of an entity.

    Works on the stored record of the entity. A number that was once assigned
    never changes by itself, otherwise the existing curve would lose its meaning.
    """

    def __init__(self, record: dict[str, Any]) -> None:
        self._record = record
        self.changed = False

    @property
    def known(self) -> dict[str, float | None]:
        """Text and number, None if the user wants no number for a text."""
        return self._record.get("numbers", {})

    @property
    def everything(self) -> dict[str, float | None]:
        """The known ones and texts that were seen but have no number."""
        return self.known | {
            text: None for text in self._record.get("seen", []) if text not in self.known
        }

    def _assign(self, names: list[str]) -> None:
        """Numbers for new texts, 1 and 0 belong to on/off, open/closed and so on."""
        numbers = self._record.setdefault("numbers", {})
        used = {number for number in numbers.values() if number is not None}
        words = any(_word_number(name) is not None for name in names)
        following = max([1 if words else -1, *map(int, used)]) + 1
        for name in names:
            if name in numbers:
                continue
            number = _word_number(name)
            if number is None or number in used:
                number, following = following, following + 1
            numbers[name] = int(number)
            used.add(number)
        self.changed = True

    def get(self, text: str, domain: str, attributes: dict[str, Any]) -> float | None:
        """Number of a text. Unknown ones get none, a guess would only confuse."""
        if text in self.known:
            number = self.known[text]
            return None if number is None else float(number)
        if domain in FREE_TEXT_DOMAINS:
            return None
        fixed = _fixed_states(domain, attributes)
        pair = pair_number(text)
        if text in fixed:
            if pair is not None and all(pair_number(x) is not None for x in fixed):
                return pair
            self._assign(fixed)
        elif pair is not None and pair not in self.known.values():
            return pair
        elif _word_number(text) is not None:
            self._assign([text])
        else:
            seen = self._record.get("seen", [])
            if (
                text not in seen
                and len(seen) < SEEN_LIMIT
                and attributes.get("device_class") not in ("timestamp", "date")
                and len(text) <= TEXT_LENGTH
                and not _LOOKS_LIKE_TIME.match(text)
            ):
                self._record["seen"] = [*seen, text]
                self.changed = True
            return None
        return float(self.known[text])


def unix_time(text: str) -> float | None:
    """Milliseconds of a date with or without a time, local if nothing else is said."""
    if not _DATE.match(text):
        return None
    try:
        return float(round(datetime.fromisoformat(text).timestamp() * 1000))
    except (ValueError, OverflowError, OSError):
        return None


def state_fields(
    state: str, rules: Rules, kind: str, number_of: Callable[[str], float | None]
) -> tuple[dict[str, FieldValue], float | None]:
    """Fields of a state, and its number if it is a measured value."""
    try:
        number = float(state)
    except ValueError:
        pass
    else:
        if not math.isfinite(number):
            return {}, None
        if rules.store == STORE_TEXT:
            return {FIELD_STATE: state}, number
        if rules.decimals is not None:
            number = round(number, rules.decimals)
        return {FIELD_VALUE: number}, number
    text = single_line(state)
    pair = pair_number(state) if kind == "pair" else None
    store = rules.store or (STORE_AUTO if pair is None else rules.store_switch)
    if store == STORE_BOOL and (known := pair_number(state)) is not None:
        return {FIELD_BOOL: bool(known)}, None
    mapped = None
    if store == STORE_TIME:
        mapped = unix_time(text)
    if store in (STORE_AUTO, STORE_NUMBER):
        mapped = number_of(text)
    if store in (STORE_TEXT, STORE_BOOL) or mapped is None:
        return {FIELD_STATE: text}, None
    if store == STORE_NUMBER:
        return {FIELD_VALUE: mapped}, None
    return {FIELD_STATE: text, FIELD_VALUE: mapped}, None


def add_attributes(
    result: dict[str, FieldValue],
    attributes: dict[str, Any],
    selected: tuple[str, ...] | str,
) -> None:
    """Add the selected attributes, field names as in HA's integration."""
    for key, value in attributes.items():
        if key in TAG_ATTRIBUTES or value is None:
            continue
        if selected != "all" and key not in selected:
            continue
        # "time" is reserved in InfluxDB
        name = f"{key}_" if key in result or key == "time" else key
        try:
            number = float(value)
        except (TypeError, ValueError):
            result[f"{name}_str"] = text = single_line(str(value))
            if not _DIGIT_TAIL.match(text):
                continue
            try:
                number = float(_DECIMAL.sub("", text))
            except ValueError:
                continue
        if math.isfinite(number):
            result[name] = number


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
    # Set for measured values only, not for states such as on/off
    number: float | None = None


class EntityLogger:
    """Applies the rules to the samples of one entity."""

    def __init__(
        self,
        entity_id: str,
        measurement: str,
        rules: Rules,
        numbers: StateNumbers | None = None,
    ) -> None:
        self.entity_id = entity_id
        self.measurement = measurement
        self.rules = rules
        self.numbers = numbers or StateNumbers({})
        # Last written point, its time also drives repetition and block time
        self.last: _Reading | None = None
        # Latest valid reading, written or not
        self.current: _Reading | None = None
        # Latest reading that was skipped by block time or minimum difference
        self.skipped: _Reading | None = None
        self.skipped_by_block = False
        # No valid value at the moment (unavailable, out of range)
        self.paused = True
        # The entity itself had no value (unavailable, unknown)
        self.missing = False
        self.last_change_ts: int | None = None
        self.seen_ts = 0
        self.rejected = 0
        self.guard = Guard()

    def configure(self, measurement: str, rules: Rules) -> None:
        """Change options at runtime, the recording goes on."""
        self.measurement = measurement
        self.rules = rules

    def clone(self) -> EntityLogger:
        """Independent copy, used to fill gaps from the HA history."""
        other = EntityLogger(self.entity_id, self.measurement, self.rules, self.numbers)
        other.last = replace(self.last) if self.last else None
        other.current = replace(self.current) if self.current else None
        other.missing = self.missing
        other.last_change_ts = self.last_change_ts
        other.seen_ts = self.seen_ts
        # What is waiting comes again from the history
        other.guard.last = self.guard.last
        return other

    def _read(self, sample: Sample) -> _Reading | None:
        if sample.state in NO_VALUE_STATES:
            return None
        domain = self.entity_id.partition(".")[0]
        values, number = state_fields(
            sample.state,
            self.rules,
            entity_kind(sample.state, domain, sample.attributes),
            lambda text: self.numbers.get(text, domain, sample.attributes),
        )
        if not values:
            return None
        if number is not None:
            low, high = self.rules.min_value, self.rules.max_value
            if (low is not None and number < low) or (high is not None and number > high):
                self.rejected += 1
                return None
        add_attributes(values, sample.attributes, self.rules.attributes)
        tags = build_tags(self.entity_id, self.measurement, sample.attributes)
        return _Reading(sample.ts, values, tags, sample.changed_by, number)

    def preview(self, sample: Sample) -> dict[str, FieldValue]:
        """Fields that would be written for a state."""
        reading = self._read(sample)
        return reading.fields if reading else {}

    def adopt(self, sample: Sample, now: int) -> list[Point]:
        """After changed options: write the present state if it looks different."""
        reading = self._read(sample)
        if self.paused or reading is None or self.current is None or self.guard.pending:
            return []
        if reading.fields == self.current.fields:
            return []
        return self.start(sample, now)

    def prime(self, sample: Sample) -> None:
        """Take over the present state without writing it."""
        self.guard.accept(sample.state)
        self.seen_ts = max(self.seen_ts, sample.ts)
        reading = self._read(sample)
        self.paused = reading is None
        self.missing = sample.state in NO_VALUE_STATES
        if reading:
            self.current = self.last = reading
            self.last_change_ts = reading.ts

    def start(self, sample: Sample, now: int) -> list[Point]:
        """Recording was just switched on: write the present value at once."""
        self.guard.accept(sample.state)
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
        if sample.ts <= max(self.seen_ts, self.guard.newest):
            return []
        return self._process(self.guard.check(sample, self.rules))

    def settle(self, state: str | None) -> list[Point]:
        """End of a history: decide about values that are still held back."""
        return self._process(self.guard.settle(state, self.rules))

    def _process(self, samples: list[Sample]) -> list[Point]:
        return [point for sample in samples for point in self._accept(sample)]

    def _accept(self, sample: Sample) -> list[Point]:
        points = self._flush_blocked(sample.ts)
        self.seen_ts = sample.ts
        reading = self._read(sample)
        was_paused, self.paused = self.paused, reading is None
        # The end of an outage is always written, also with the same value as before
        returned, self.missing = self.missing, sample.state in NO_VALUE_STATES
        if reading is None:
            return points
        previous = self.current
        self.current = reading
        if previous is None or previous.fields != reading.fields:
            self.last_change_ts = reading.ts

        last = self.last
        if last is None:
            return [*points, self._write(reading)]
        if self.rules.mode == MODE_CHANGES and not returned:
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
            and not returned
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
        self._follow_clock(now)
        points = self._process(self.guard.expire(now))
        if self.guard.pending:
            # The old value may no longer be true, so it is not repeated
            return points
        points += self._flush_blocked(now)
        if (
            not self.rules.repeat_min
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

    def _follow_clock(self, now: int) -> None:
        """The clock was wrong and went back: do not wait until it catches up."""
        if self.guard.newest > now + 10 * SECOND:
            self.guard.accept("")
        if self.seen_ts <= now + 10 * SECOND:
            return
        self.seen_ts = now
        for name in ("last", "current", "skipped"):
            if (reading := getattr(self, name)) and reading.ts > now:
                setattr(self, name, replace(reading, ts=now))

    def _below_delta(self, reading: _Reading, last: _Reading) -> bool:
        if not self.rules.min_delta:
            return False
        a, b = reading.number, last.number
        if a is None or b is None:
            return False
        rest = [
            {k: v for k, v in x.fields.items() if k not in (FIELD_VALUE, FIELD_STATE)}
            for x in (reading, last)
        ]
        if rest[0] != rest[1]:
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
        if (
            self.rules.hold_min
            and not was_paused
            and previous is not None
            and previous.fields != reading.fields
            and reading.ts - base.ts >= self._quiet(reading, previous)
        ):
            held = replace(previous, ts=reading.ts - MILLISECOND, changed_by=None)
            points.append(self._point(held, repeated=True))
        return points

    def _quiet(self, reading: _Reading, previous: _Reading) -> int:
        """After this time without a point a change gets a step."""
        if reading.number is None and any(
            reading.fields.get(name) != previous.fields.get(name)
            for name in (FIELD_VALUE, FIELD_BOOL)
        ):
            # There is nothing between two states, so it is never a slope
            return 2 * MILLISECOND
        return int((self.rules.hold_min or 0) * 60 * SECOND)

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
