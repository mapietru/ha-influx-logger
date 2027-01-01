"""Queue and size estimate without Home Assistant and database."""

import asyncio
import json
import time

from influx_logger.care import Care
from influx_logger.errors import NotPossible
from influx_logger.jobs import KEPT, Job, Queue
from influx_logger.settings import Settings
from influx_logger.sizes import weight
import pytest


def make(path, run):
    tasks = set()

    def spawn(coroutine):
        task = asyncio.create_task(coroutine)
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    return Queue(path, run, spawn)


async def finish(job, _):
    await asyncio.sleep(0)
    job.state = "done"


async def test_order_and_memory(tmp_path):
    path = tmp_path / "jobs.json"
    order = []

    async def run(job, data):
        order.append(data["n"])
        await finish(job, data)

    queue = make(path, run)
    for n in range(KEPT + 10):
        queue.add(Job("change", "x"), {"n": n, "password": "secret"})
    assert [job.state for job in queue.jobs[:2]] == ["running", "waiting"]
    assert len({job.id for job in queue.jobs}) == KEPT + 10
    while queue.running:  # noqa: ASYNC110
        await asyncio.sleep(0)
    assert order == list(range(KEPT + 10))
    # Only the last ones stay, without anything confidential
    assert len(queue.jobs) == KEPT
    assert "secret" not in path.read_text("utf-8")
    assert [job.id for job in make(path, run).jobs] == [job.id for job in queue.jobs]


async def test_twice_the_same_is_refused(tmp_path):
    queue = make(tmp_path / "jobs.json", finish)
    queue.add(Job("change", "x"), {"factor": 2})
    with pytest.raises(NotPossible):
        queue.add(Job("change", "x"), {"factor": 2})
    while queue.running:  # noqa: ASYNC110
        await asyncio.sleep(0)
    queue.add(Job("change", "x"), {"factor": 2})


def test_unfinished_jobs_stay_undone_after_a_start(tmp_path):
    path = tmp_path / "jobs.json"
    saved = [
        {"kind": "drop", "title": "a", "id": "1", "state": "running", "started": 5.0},
        # Written by a later version
        {"kind": "drop", "title": "b", "id": "2", "state": "waiting", "new": 1},
    ]
    path.write_text(json.dumps(saved), "utf-8")
    queue = Queue(path, finish, lambda _: pytest.fail("must not start"))
    assert [job.state for job in queue.jobs] == ["failed", "failed"]
    assert "nichts passiert" in queue.jobs[1].error
    assert not queue.running and not queue.waiting
    for damaged in ("", "{", '{"a": 1}', "[1]"):
        path.write_text(damaged, "utf-8")
        assert Queue(path, finish, lambda _: None).jobs == []


class Fake:
    """Just enough of the service for the nights."""

    def __init__(self, path):
        self.settings = Settings(path / "settings.json")
        self.edit_lock = asyncio.Lock()
        self.loggers = {}
        self.tasks = []

    def spawn(self, coroutine):
        self.tasks.append(asyncio.create_task(coroutine))

    def background(self):
        return []

    def values_changed(self):
        pass


async def test_quiet_nights_need_one_line(tmp_path):
    fake = Fake(tmp_path)
    care = Care(fake, tmp_path)
    assert care.list()["planned"] is None
    rule = {"days": 1, "seconds": 300, "done": 0}
    fake.settings.entity("sensor.a")["condense"] = rule
    planned = care.list()["planned"]
    assert planned["count"] == 1
    assert time.localtime(planned["at"]).tm_hour == 2
    assert -4 * 3600 < planned["at"] - time.time() < 86_400 + 3600
    for _ in range(4):
        await care.start({"kind": "rules"})
        await asyncio.gather(*fake.tasks)
    assert [job.kind for job in care.queue.jobs] == ["rules"]
    assert care.queue.jobs[0].text == "Es gab noch nichts zu verdichten."


def test_weight_by_kind_of_values():
    """Same order as measured on a real InfluxDB."""
    numbers = weight({"value": 1000}, {"value": "float"})
    switch = weight({"value": 1000, "state": 1000}, {"value": "float", "state": "string"})
    many = weight({"value": 1000, "a": 1000}, {"value": "float", "a": "float"})
    text = weight({"state": 1000}, {"state": "string"})
    assert text < numbers < switch < many
