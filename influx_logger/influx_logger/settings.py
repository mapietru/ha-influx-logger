"""Settings of the app, stored as one JSON file in the data folder."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from .influx_v1 import Connection
from .rules import MODE_ALL, MODE_CHANGES, Rules

_LOGGER = logging.getLogger(__name__)

DEFAULT_LABEL = "Influx"

_NUMBERS = ("repeat_min", "min_delta", "block_s", "min_value", "max_value", "hold_min")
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


class Settings:
    """Defaults, database access and the options of each entity."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.connection = Connection()
        self.label = DEFAULT_LABEL
        self.defaults: dict[str, Any] = {}
        # entity id -> {on, manual, reg_id, since, rules, measurement, renamed_from}
        self.entities: dict[str, dict[str, Any]] = {}
        if path.exists():
            self._load(json.loads(path.read_text("utf-8")))

    def _load(self, data: dict[str, Any]) -> None:
        self.connection = Connection(**data.get("connection", {}))
        self.label = data.get("label", DEFAULT_LABEL)
        self.defaults = data.get("defaults", {})
        self.entities = data.get("entities", {})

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
            "defaults": self.defaults,
            "entities": self.entities,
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

    def measurement(self, entity_id: str) -> str:
        """Name in InfluxDB."""
        return self.entities.get(entity_id, {}).get("measurement") or entity_id
