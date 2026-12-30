"""InfluxDB line protocol. All timestamps are integer nanoseconds since the epoch."""

from __future__ import annotations

from dataclasses import dataclass, field

type FieldValue = float | int | bool | str


@dataclass(slots=True)
class Point:
    """One point of one series."""

    measurement: str
    tags: dict[str, str]
    fields: dict[str, FieldValue]
    ts: int = 0
    # Fields whose values must be written as InfluxDB integers. Only used when
    # existing points are restored, the logger itself writes floats.
    int_fields: frozenset[str] = field(default_factory=frozenset)


def single_line(value: str) -> str:
    """Line protocol has no escape for line breaks, replace them by spaces."""
    return " ".join(value.splitlines())


def _escape_key(value: str) -> str:
    # Same escaping as the client library used by HA's own integration, so both
    # write into the same series.
    value = single_line(value).replace("\\", "\\\\")
    value = value.replace(" ", "\\ ").replace(",", "\\,").replace("=", "\\=")
    return value + " " if value.endswith("\\") else value


def _format(value: FieldValue, as_int: bool) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        text = single_line(value).replace("\\", "\\\\").replace('"', '\\"')
        return f'"{text}"'
    if as_int:
        return f"{int(value)}i"
    return repr(float(value))


def to_line(point: Point) -> str:
    """Serialise a point."""
    head = _escape_key(point.measurement)
    for key in sorted(point.tags):
        if point.tags[key] != "":
            head += f",{_escape_key(key)}={_escape_key(point.tags[key])}"
    body = ",".join(
        f"{_escape_key(key)}={_format(value, key in point.int_fields)}"
        for key, value in point.fields.items()
    )
    return f"{head} {body} {point.ts}"


def _split(line: str, separator: str) -> list[str]:
    """Split at a separator that is neither escaped nor inside a string."""
    parts, start, quoted, i = [], 0, False, 0
    while i < len(line):
        char = line[i]
        if char == "\\":
            i += 1
        elif char == '"':
            quoted = not quoted
        elif char == separator and not quoted:
            parts.append(line[start:i])
            start = i + 1
        i += 1
    return [*parts, line[start:]]


def without_field(line: str, measurement: str, name: str) -> str | None:
    """A line without one field, None if no field is left."""
    prefix = _escape_key(measurement)
    if not line.startswith((prefix + ",", prefix + " ")):
        return line
    # A quotation mark in a tag is an ordinary character, so the tags are skipped
    end = 0
    while line[end] != " ":
        end += 2 if line[end] == "\\" else 1
    body, _, ts = line[end + 1 :].rpartition(" ")
    unwanted = _escape_key(name) + "="
    fields = [part for part in _split(body, ",") if not part.startswith(unwanted)]
    return f"{line[:end]} {','.join(fields)} {ts}" if fields else None
