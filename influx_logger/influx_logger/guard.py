"""Holds back impossible values until it is clear whether they are real.

A counter that shows 0 for a moment after a restart would ruin every evaluation.
A suspicious value waits: if it stays, it is written with its original time, if
the old value comes back, it is dropped and listed for the user.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .rules import Rules, Sample

HOLD_NS = 120 * 1_000_000_000
# A counter may go back a little, HA does not take that for a reset either
DROP_LIMIT = 0.9
PENDING_LIMIT = 1000

CHECK_OFF = "off"
CHECK_COUNTER = "counter"
CHECK_ON = "on"
CHECKS = (CHECK_OFF, CHECK_COUNTER, CHECK_ON)


@dataclass(slots=True)
class Dropped:
    """A value that was not written."""

    ts: int
    state: str
    reason: str
    before: float
    after: float


def _number(state: str) -> float | None:
    try:
        number = float(state)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def is_counter(attributes: dict[str, Any], rules: Rules) -> bool:
    """Is a sudden drop impossible for this entity?"""
    return rules.check == CHECK_ON or (
        rules.check == CHECK_COUNTER
        and attributes.get("state_class") == "total_increasing"
    )


class Guard:
    """Decides for one entity which samples may pass."""

    def __init__(self) -> None:
        self.last: float | None = None
        self.pending: list[Sample] = []
        self.dropped: list[Dropped] = []
        self._reason = ""
        # Since when the suspicious value is there without interruption
        self._since: int | None = None

    @property
    def newest(self) -> int:
        """Time of the newest waiting sample."""
        return self.pending[-1].ts if self.pending else 0

    def accept(self, state: str) -> None:
        """Take over a value without any check."""
        self.pending.clear()
        self._since = None
        if (number := _number(state)) is not None:
            self.last = number

    def _suspicious(self, number: float, sample: Sample, rules: Rules) -> str:
        if self.last is None:
            return ""
        if rules.zero and number == 0 and self.last != 0:
            return "zero"
        if is_counter(sample.attributes, rules) and number < self.last * DROP_LIMIT:
            return "drop"
        if rules.max_jump and abs(number - self.last) > rules.max_jump:
            return "jump"
        return ""

    def check(self, sample: Sample, rules: Rules) -> list[Sample]:
        """All samples that may be processed now, oldest first."""
        released = self.expire(sample.ts)
        number = _number(sample.state)
        if number is None:
            if self.pending:
                self.pending.append(sample)
                self._since = None
                return released
            return [*released, sample]
        low, high = rules.min_value, rules.max_value
        if (low is not None and number < low) or (high is not None and number > high):
            # Refused anyway, must not become the measure for the next one
            return released if self.pending else [*released, sample]
        if reason := self._suspicious(number, sample, rules):
            self._reason = self._reason if self.pending else reason
            self.pending.append(sample)
            self._since = sample.ts if self._since is None else self._since
            if len(self.pending) >= PENDING_LIMIT:
                released += self._release()
            return released
        released += self._drop(number)
        self.last = number
        return [*released, sample]

    def expire(self, now: int) -> list[Sample]:
        """The suspicious value stayed long enough, so it is real."""
        if self._since is None or now - self._since < HOLD_NS:
            return []
        return self._release()

    def settle(self, state: str | None, rules: Rules) -> list[Sample]:
        """End of a history: the present state decides about the rest."""
        if not self.pending:
            return []
        number = None if state is None else _number(state)
        if number is None or self._suspicious(number, self.pending[-1], rules):
            return self._release()
        return self._drop(number)

    def _release(self) -> list[Sample]:
        waiting, self.pending = self.pending, []
        self._since = None
        numbers = [n for s in waiting if (n := _number(s.state)) is not None]
        self.last = numbers[-1] if numbers else self.last
        return waiting

    def _drop(self, after: float) -> list[Sample]:
        waiting, self.pending = self.pending, []
        self._since = None
        self.dropped += [
            Dropped(s.ts, s.state, self._reason, self.last or 0.0, after)
            for s in waiting
            if _number(s.state) is not None
        ]
        return [s for s in waiting if _number(s.state) is None]
