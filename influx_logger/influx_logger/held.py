"""Values that were held back, until the user has decided."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
import time
from typing import Any

LIMIT = 500
KEEP_DAYS = 60


class Held:
    """List of values that were not written."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.items: list[dict[str, Any]] = []
        with contextlib.suppress(OSError, ValueError):
            self.items = json.loads(path.read_text("utf-8"))

    def add(self, entity_id: str, name: str, unit: str | None, found: list[Any]) -> bool:
        """Remember values, True if there are new ones."""
        known = {item["id"] for item in self.items}
        new = [
            {
                "id": f"{entity_id}@{x.ts}",
                "entity": entity_id,
                "name": name,
                "unit": unit,
                "time": str(x.ts),
                "state": x.state,
                "reason": x.reason,
                "before": x.before,
                "after": x.after,
                "at": time.time(),
            }
            for x in found
            if f"{entity_id}@{x.ts}" not in known
        ]
        if new:
            limit = time.time() - KEEP_DAYS * 86_400
            self.items = [x for x in self.items + new if x["at"] > limit][-LIMIT:]
            self._save()
        return bool(new)

    def take(self, ids: list[str]) -> list[dict[str, Any]]:
        """The chosen ones."""
        return [item for item in self.items if item["id"] in ids]

    def remove(self, ids: list[str]) -> None:
        """Decided."""
        self.items = [item for item in self.items if item["id"] not in ids]
        self._save()

    def _save(self) -> None:
        temp = self._path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.items, ensure_ascii=False), "utf-8")
        temp.rename(self._path)
