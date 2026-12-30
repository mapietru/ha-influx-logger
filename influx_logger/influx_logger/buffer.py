"""Buffer in memory, on disk only while the database is away.

A segment on disk is written when the memory is full or the app stops. In
normal operation nothing is written to the disk.
"""

from __future__ import annotations

from collections import deque
import gzip
import logging
import os
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

MEMORY_LIMIT = 100_000
SEGMENT_LIMIT = 50
_SUFFIX = ".lp.gz"


class Buffer:
    """Lines waiting to be written, oldest first."""

    def __init__(
        self, folder: Path, limit: int = MEMORY_LIMIT, segments: int = SEGMENT_LIMIT
    ) -> None:
        self._folder = folder
        self._limit = limit
        self._segment_limit = segments
        self._lines: deque[str] = deque()
        self.dropped = 0
        folder.mkdir(parents=True, exist_ok=True)
        for leftover in folder.glob("*.tmp"):
            leftover.unlink()
        self._segments: dict[Path, int] = {
            path: int(path.name.split("-")[1].split(".")[0])
            for path in sorted(folder.glob(f"*{_SUFFIX}"))
        }

    @property
    def limit(self) -> int:
        """Number of values the memory holds."""
        return self._limit

    @property
    def in_memory(self) -> int:
        """Waiting values in memory."""
        return len(self._lines)

    @property
    def on_disk(self) -> int:
        """Waiting values on disk."""
        return sum(self._segments.values())

    def add(self, lines: list[str]) -> None:
        """Append lines, a full memory is moved to the disk."""
        self._lines.extend(lines)
        if len(self._lines) >= self._limit:
            self.spill()

    def take(self, count: int) -> list[str]:
        """Remove the oldest lines from memory in order to write them."""
        return [self._lines.popleft() for _ in range(min(count, len(self._lines)))]

    def put_back(self, lines: list[str]) -> None:
        """Return lines that could not be written."""
        self._lines.extendleft(reversed(lines))

    def spill(self) -> None:
        """Move everything from memory to a new segment on disk."""
        if not self._lines:
            return
        number = 1 + max(
            (int(path.name.split("-")[0]) for path in self._segments), default=0
        )
        path = self._folder / f"{number:08d}-{len(self._lines)}{_SUFFIX}"
        temp = path.with_suffix(".tmp")
        try:
            with open(temp, "wb") as raw:
                with gzip.open(raw, "wt", encoding="utf-8", compresslevel=1) as file:
                    file.write("\n".join(self._lines))
                raw.flush()
                os.fsync(raw.fileno())
            temp.rename(path)
        except OSError as err:
            _LOGGER.error("Buffer could not be saved to disk: %s", err)
            temp.unlink(missing_ok=True)
            # Disk full: keep the newest values instead of growing without limit
            while len(self._lines) > 2 * self._limit:
                self._lines.popleft()
                self.dropped += 1
            return
        self._segments[path] = len(self._lines)
        self._lines.clear()
        while len(self._segments) > self._segment_limit:
            oldest = min(self._segments)
            self.dropped += self._segments.pop(oldest)
            oldest.unlink(missing_ok=True)
            _LOGGER.error("Buffer on disk is full, the oldest values were dropped")

    def next_segment(self) -> Path | None:
        """Oldest segment on disk."""
        return min(self._segments, default=None)

    @staticmethod
    def read_segment(path: Path) -> list[str]:
        """Lines of a segment, a damaged file yields what is readable."""
        lines: list[str] = []
        try:
            with gzip.open(path, "rt", encoding="utf-8") as file:
                lines.extend(line.rstrip("\n") for line in file)
        except (OSError, EOFError, UnicodeDecodeError) as err:
            _LOGGER.error("Buffer file %s is damaged: %s", path.name, err)
        return [line for line in lines if line]

    def remove_segment(self, path: Path) -> None:
        """Delete a segment after it was written to the database."""
        self._segments.pop(path, None)
        path.unlink(missing_ok=True)
