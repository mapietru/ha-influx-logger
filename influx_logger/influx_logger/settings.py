"""Settings of the app, stored as one JSON file in the data folder."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from .guard import CHECKS
from .influx_v1 import Connection
from .rules import MODE_ALL, MODE_CHANGES, STORE_TIME, STORES, Rules, StateNumbers

_LOGGER = logging.getLogger(__name__)

DEFAULT_LABEL = "Influx"

_NUMBERS = (
    "repeat_min", "min_delta", "block_s", "min_value", "max_value", "hold_min",
    "max_jump", "silent_h",
)  # fmt: skip
_SIGNED = ("min_value", "max_value")


class InvalidSettings(ValueError):
    """The user entered something that can't be used."""


def clean_rules(data: dict[str, Any]) -> dict[str, Any]:
    """Check options from the UI, unset options are left out."""
    result: dict[str, Any] = {}
    if (mode := data.get("mode")) is not None:
        if mode not in (MODE_CHANGES, MODE_ALL):
            raise InvalidSettings("Unbekannte Aufzeichnungsart.")
        result["mode"] = mode
    for name in ("store", "store_switch"):
        if (store := data.get(name)) is not None:
            if store not in STORES or (name, store) == ("store_switch", STORE_TIME):
                raise InvalidSettings("Unbekannte Speicherart.")
            result[name] = store
    if (check := data.get("check")) is not None:
        if check not in CHECKS:
            raise InvalidSettings("Unbekannte Prüfung.")
        result["check"] = check
    if (zero := data.get("zero")) is not None:
        if not isinstance(zero, bool):
            raise InvalidSettings("Unbekannte Prüfung.")
        result["zero"] = zero
    for name in _NUMBERS:
        if (value := data.get(name)) is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidSettings("Bitte nur Zahlen eingeben.")
        if not abs(value) < 1e15:
            raise InvalidSettings("Die Zahl ist zu groß.")
        if value < 0 and name not in _SIGNED:
            raise InvalidSettings("Negative Werte sind hier nicht möglich.")
        result[name] = value
    if 0 < result.get("repeat_min", 0) < 1 / 60:
        raise InvalidSettings("Wiederholen geht frühestens nach einer Sekunde.")
    low, high = result.get("min_value"), result.get("max_value")
    if low is not None and high is not None and low > high:
        raise InvalidSettings("Der kleinste Wert ist größer als der größte.")
    if (decimals := data.get("decimals")) is not None:
        if isinstance(decimals, bool) or decimals not in range(11):
            raise InvalidSettings("Nachkommastellen: 0 bis 10.")
        result["decimals"] = int(decimals)
    if (attributes := data.get("attributes")) is not None:
        if attributes != "all" and not (
            isinstance(attributes, list) and all(isinstance(a, str) for a in attributes)
        ):
            raise InvalidSettings("Ungültige Attribute.")
        result["attributes"] = attributes
    return result


def clean_numbers(data: Any) -> dict[str, float | None]:
    """Check the numbers for texts, None means text only."""
    if not isinstance(data, dict) or len(data) > 200:
        raise InvalidSettings("Zu viele Texte.")
    for text, number in data.items():
        if not text.strip() or len(text) > 255 or "\n" in text:
            raise InvalidSettings("Dieser Text geht nicht.")
        if number is not None and (
            isinstance(number, bool)
            or not isinstance(number, (int, float))
            or not abs(number) < 1e15
        ):
            raise InvalidSettings("Bitte nur Zahlen eingeben.")
    return dict(data)


class Settings:
    """Defaults, database access and the options of each entity."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.connection = Connection()
        self.label = DEFAULT_LABEL
        # Known id, so that a label renamed in HA is still found
        self.label_id: str | None = None
        self.defaults: dict[str, Any] = {}
        # entity id -> {on, manual, reg_id, since, rules, measurement, renamed_from,
        # numbers, seen, condense: {days, seconds, done, method}}
        self.entities: dict[str, dict[str, Any]] = {}
        # Measurements of others that must never be offered for deletion
        self.keep: list[str] = []
        if path.exists():
            self._load(json.loads(path.read_text("utf-8")))

    def _load(self, data: dict[str, Any]) -> None:
        self.connection = Connection(**data.get("connection", {}))
        self.label = data.get("label", DEFAULT_LABEL)
        self.label_id = data.get("label_id")
        self.defaults = data.get("defaults", {})
        self.entities = data.get("entities", {})
        self.keep = data.get("keep", [])

    def save(self) -> None:
        """Store atomically, readable for the app only (contains the password)."""
        connection = self.connection
        data = {
            "version": 1,
            "connection": {
                "url": connection.url,
                "database": connection.database,
                "username": connection.username,
                "password": connection.password,
            },
            "label": self.label,
            "label_id": self.label_id,
            "defaults": self.defaults,
            "entities": self.entities,
            "keep": self.keep,
        }
        temp = self._path.with_suffix(".tmp")
        handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=1)
            file.flush()
            os.fsync(file.fileno())
        temp.rename(self._path)

    def entity(self, entity_id: str) -> dict[str, Any]:
        """Record of an entity, created on demand."""
        return self.entities.setdefault(entity_id, {})

    def rules(self, entity_id: str) -> Rules:
        """Effective options."""
        own = self.entities.get(entity_id, {}).get("rules", {})
        return Rules.merge(self.defaults, own)

    def numbers(self, entity_id: str) -> StateNumbers:
        """Numbers for the texts of an entity."""
        return StateNumbers(self.entity(entity_id))

    def measurement(self, entity_id: str) -> str:
        """Name in InfluxDB."""
        return self.entities.get(entity_id, {}).get("measurement") or entity_id
