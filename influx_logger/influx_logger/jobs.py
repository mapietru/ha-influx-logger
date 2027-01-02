"""Queue of the jobs: one works, the others wait, the last ones stay visible."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Coroutine
import contextlib
from dataclasses import asdict, dataclass, fields
import json
import logging
from pathlib import Path
import time
from typing import Any

from .errors import NotPossible

_LOGGER = logging.getLogger(__name__)

WAITING = "waiting"
RUNNING = "running"
CANCELLED = "cancelled"
FAILED = "failed"
# Finished jobs that stay visible
KEPT = 30
MOST_WAITING = 50


@dataclass(slots=True)
class Job:
    """A job that waits, works or is over."""

    kind: str
    title: str
    # What it is about, for the list
    target: str = ""
    id: str = ""
    state: str = WAITING
    done: int = 0
    total: int = 0
    # What is counted
    unit: str = "Werte"
    # What it does right now, and what it is waiting for
    step: str = ""
    waits: str = ""
    text: str = ""
    error: str = ""
    # Entry of the log, for undo
    entry: str = ""
    # Measurement that was made by the job
    made: str = ""
    created: float = 0
    started: float = 0
    ended: float = 0


class Queue:
    """Runs one job after the other."""

    def __init__(
        self,
        path: Path,
        run: Callable[[Job, dict[str, Any]], Awaitable[None]],
        spawn: Callable[[Coroutine[Any, Any, None]], Any],
    ) -> None:
        self._path = path
        self._run = run
        self._spawn = spawn
        # Oldest first. What a job needs stays in memory only, there can be a
        # password in it.
        self.jobs: list[Job] = []
        self._data: dict[str, dict[str, Any]] = {}
        # The present or the last job
        self.current: Job | None = None
        # The present job has to stop
        self.cancelled = False
        self._load()

    def _load(self) -> None:
        known = {field.name for field in fields(Job)}
        with contextlib.suppress(OSError, ValueError, TypeError, AttributeError):
            self.jobs = [
                Job(**{key: x for key, x in item.items() if key in known})
                for item in json.loads(self._path.read_text("utf-8"))
            ]
        for job in self.jobs:
            if job.state not in (WAITING, RUNNING):
                continue
            # Nothing goes on by itself after a start, the preview is outdated
            job.error = (
                "Die App wurde vorher beendet, es ist nichts passiert."
                if job.state == WAITING
                else "Die App wurde währenddessen beendet."
            )
            job.state, job.ended = FAILED, job.started or job.created

    def save(self) -> None:
        """Remember the list, without it only the display suffers."""
        over = [job for job in self.jobs if job.state not in (WAITING, RUNNING)]
        gone = {job.id for job in over[:-KEPT]}
        self.jobs = [job for job in self.jobs if job.id not in gone]
        try:
            temp = self._path.with_suffix(".tmp")
            temp.write_text(
                json.dumps([asdict(job) for job in self.jobs], ensure_ascii=False),
                "utf-8",
            )
            temp.rename(self._path)
        except OSError as err:
            _LOGGER.warning("List of jobs could not be saved: %s", err)

    @property
    def running(self) -> bool:
        """Is a job at work?"""
        return self.current is not None and self.current.state == RUNNING

    @property
    def waiting(self) -> list[Job]:
        """Jobs in the order they will run."""
        return [job for job in self.jobs if job.state == WAITING]

    def requests(self) -> list[dict[str, Any]]:
        """What the working and the waiting jobs have to do."""
        return list(self._data.values())

    def add(self, job: Job, data: dict[str, Any]) -> Job:
        """Start a job, or let it wait for the ones before."""
        if data in self._data.values():
            raise NotPossible("Genau dieser Auftrag läuft oder wartet schon.")
        if len(self._data) > MOST_WAITING:
            raise NotPossible("Es warten schon zu viele Aufträge.")
        now = time.time()
        newest = max((int(x.id) for x in self.jobs if x.id.isdigit()), default=0)
        job.id, job.created = str(max(newest + 1, time.time_ns() // 1_000_000)), now
        self.jobs.append(job)
        self._data[job.id] = data
        if not self.running:
            self._begin(job)
            self._spawn(self._work())
        self.save()
        return job

    def _begin(self, job: Job) -> None:
        job.state, job.started = RUNNING, time.time()
        self.current = job
        self.cancelled = False

    async def _work(self) -> None:
        while self.running:
            job = self.current
            try:
                await self._run(job, self._data[job.id])
            finally:
                # Also when the app stops, the next start tells about it
                job.ended = time.time()
                job.step = job.waits = ""
                self._data.pop(job.id, None)
            if waiting := self.waiting:
                self._begin(waiting[0])
            self.save()

    def cancel(self, job_id: str | None = None) -> None:
        """Stop the working job, or strike out a waiting one."""
        for job in self.waiting:
            if job.id == job_id:
                job.state, job.ended = CANCELLED, time.time()
                job.text = "Vor dem Start gestrichen."
                self._data.pop(job.id, None)
                self.save()
                return
        if self.running and job_id in (None, self.current.id):
            self.cancelled = True

    def forget(self, job: Job) -> None:
        """Leave out a job that says nothing."""
        self.jobs = [x for x in self.jobs if x is not job]
