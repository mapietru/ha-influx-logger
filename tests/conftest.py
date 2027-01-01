"""Real Home Assistant and real InfluxDB 1.x for the live tests.

HA_URL must point to a fresh instance that was never set up, INFLUX_URL to an
InfluxDB with the admin user of INFLUX_USER and INFLUX_PASSWORD. Without them the
live tests are skipped.
"""

import asyncio
import contextlib
import itertools
import os
import signal
import sys
import time

import aiohttp
import pytest
import pytest_asyncio

HA_URL = os.environ.get("HA_URL")
INFLUX_URL = os.environ.get("INFLUX_URL")
INFLUX_USER = os.environ.get("INFLUX_USER", "admin")
INFLUX_PASSWORD = os.environ.get("INFLUX_PASSWORD", "admin")
LOGIN = aiohttp.encode_basic_auth(INFLUX_USER, INFLUX_PASSWORD)
DATABASE = "influx_logger_test"


def pytest_collection_modifyitems(items):
    if HA_URL and INFLUX_URL:
        return
    for item in items:
        if "test_live" in item.nodeid or "test_ui" in item.nodeid:
            item.add_marker(pytest.mark.skip(reason="HA_URL or INFLUX_URL not set"))


async def wait_for(check, timeout=30, what=""):
    """Repeat a check until it returns something true."""
    end = time.monotonic() + timeout
    while True:
        result = await check()
        if result:
            return result
        assert time.monotonic() < end, f"Timeout: {what or check}"
        await asyncio.sleep(0.2)


class Cable:
    """TCP connection that can be unplugged."""

    def __init__(self, url):
        host, _, port = url.removeprefix("http://").partition(":")
        self.target = (host, int(port))
        self.server = None
        self.port = 0
        self.writers = set()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    async def plug(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        self.port = self.server.sockets[0].getsockname()[1]

    async def unplug(self):
        self.server.close()
        for writer in list(self.writers):
            writer.close()
        await asyncio.sleep(0.1)

    async def _serve(self, reader, writer):
        try:
            remote_reader, remote_writer = await asyncio.open_connection(*self.target)
        except OSError:
            writer.close()
            return
        self.writers |= {writer, remote_writer}

        async def copy(source, sink):
            with contextlib.suppress(OSError):
                while data := await source.read(65536):
                    sink.write(data)
                    await sink.drain()
            sink.close()

        await asyncio.gather(copy(reader, remote_writer), copy(remote_reader, writer))
        self.writers -= {writer, remote_writer}


class HomeAssistantControl:
    """Changes states and the registry like a user."""

    def __init__(self, session, token):
        self.session = session
        self.token = token
        self.ids = itertools.count(1)
        self.socket = None

    async def connect(self):
        self.socket = await self.session.ws_connect(HA_URL + "/api/websocket")
        await self.socket.receive_json()
        await self.socket.send_json({"type": "auth", "access_token": self.token})
        assert (await self.socket.receive_json())["type"] == "auth_ok"

    async def command(self, kind, **data):
        # HA closes a socket that was idle during a long test
        await self.connect()
        number = next(self.ids)
        await self.socket.send_json({"id": number, "type": kind, **data})
        message = await self.socket.receive_json()
        await self.socket.close()
        assert message["id"] == number and message["success"], message
        return message["result"]

    async def call(self, service, **data):
        domain, _, name = service.partition(".")
        await self.command("call_service", domain=domain, service=name, service_data=data)

    async def state(self, entity_id, state, **attributes):
        async with self.session.post(
            f"{HA_URL}/api/states/{entity_id}",
            json={"state": str(state), "attributes": attributes},
            headers={"Authorization": f"Bearer {self.token}"},
        ) as response:
            assert response.status < 300, await response.text()
        # The app needs a moment to receive the event
        await asyncio.sleep(0.1)

    async def labels(self, entity_id, labels):
        await self.command(
            "config/entity_registry/update", entity_id=entity_id, labels=labels
        )


class InfluxControl:
    """Looks into the database directly."""

    headers = {"Authorization": LOGIN}  # noqa: RUF012

    def __init__(self, session):
        self.session = session

    async def query(self, statement, database=DATABASE):
        async with self.session.post(
            INFLUX_URL + "/query",
            params={"q": statement, "db": database, "epoch": "ns"},
            headers={"Authorization": LOGIN},
        ) as response:
            body = await response.json()
        assert "error" not in body["results"][0], body
        return body["results"][0].get("series", [])

    async def rows(self, measurement, fields="*"):
        series = await self.query(f'SELECT {fields} FROM "{measurement}"')
        if not series:
            return []
        return [
            {
                k: v
                for k, v in zip(series[0]["columns"], row, strict=True)
                if v is not None
            }
            for row in series[0]["values"]
        ]

    async def values(self, measurement):
        return [row["value"] for row in await self.rows(measurement, '"value"')]

    async def changes(self, measurement, fields='"value"'):
        """What came from Home Assistant, without steps and repetitions."""
        if fields != "*":
            fields += ',"logger_repeated"'
        rows = await self.rows(measurement, fields)
        rows = [row for row in rows if "logger_repeated" not in row]
        return [row for row in rows if set(row) > {"time"}]

    async def write(self, line):
        async with self.session.post(
            INFLUX_URL + "/write",
            params={"db": DATABASE},
            data=line,
            headers={"Authorization": LOGIN},
        ) as response:
            assert response.status == 204, await response.text()


class App:
    """The app as its own process."""

    def __init__(self, session, folder, token, ha, influx):
        self.session = session
        self.folder = folder
        self.token = token
        self.ha = ha
        self.influx = influx
        self.process = None
        self.port = int(os.environ.get("APP_PORT", "18199"))
        self.log = open(folder / "app.log", "ab")  # noqa: SIM115

    async def start(self, **env):
        self.process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "influx_logger",
            cwd="influx_logger",
            env=os.environ
            | {
                "DATA_DIR": str(self.folder),
                "HA_URL": self.ha.url,
                "SUPERVISOR_TOKEN": self.token,
                "ALLOWED_REMOTE": "127.0.0.1",
                "LISTEN": "127.0.0.1",
                "PORT": str(self.port),
            }
            | env,
            stdout=self.log,
            stderr=self.log,
        )

        async def ready():
            assert self.process.returncode is None, "app stopped"
            with contextlib.suppress(aiohttp.ClientError):
                return (await self.get("status"))["ha"]["connected"]

        await wait_for(ready, what="app start")

    async def stop(self, kill=False):
        self.process.send_signal(signal.SIGKILL if kill else signal.SIGTERM)
        started = time.monotonic()
        code = await asyncio.wait_for(self.process.wait(), 10)
        assert kill or code == 0
        return time.monotonic() - started

    async def request(self, method, path, body=None, status=200):
        async with self.session.request(
            method, f"http://127.0.0.1:{self.port}/api/{path}", json=body
        ) as response:
            data = await response.json()
            assert response.status == status, data
            return data

    async def get(self, path):
        async with self.session.get(
            f"http://127.0.0.1:{self.port}/api/{path}"
        ) as response:
            data = await response.json()
            assert response.status == 200, data
            return data

    async def enable(self, entity_id, on=True):
        await self.request("POST", f"entities/{entity_id}/enabled", {"on": on})

    async def rules(self, entity_id, measurement=None, **rules):
        await self.request(
            "PUT", f"entities/{entity_id}", {"rules": rules, "measurement": measurement}
        )

    def access(self, **changes):
        return {
            "url": self.influx.url,
            "database": DATABASE,
            "username": INFLUX_USER,
            "password": INFLUX_PASSWORD,
        } | changes


@pytest_asyncio.fixture(autouse=True)
async def full_hour(request):
    """NOW of the live tests is the full hour, also if the run began in an earlier one."""
    if "app" not in request.fixturenames:
        return
    left = 3600 - time.time() % 3600
    if left < 45:
        # The app talks through the cables of this process, they have to go on
        await asyncio.sleep(left + 1)
    hour = 3600 * 10**9
    for name, module in list(sys.modules.items()):
        if name.startswith("test_") and hasattr(module, "NOW"):
            module.NOW = time.time_ns() // hour * hour


@pytest_asyncio.fixture(scope="session")
async def session():
    async with aiohttp.ClientSession() as session:
        yield session


@pytest_asyncio.fixture(scope="session")
async def ha(session):
    client = HA_URL + "/"
    token_file = os.environ.get("HA_TOKEN_FILE")
    if token_file and os.path.exists(token_file):
        with open(token_file) as file:
            token = file.read()
    else:
        user = {"name": "Tester", "username": "tester", "password": "test-only"}
        async with session.post(
            HA_URL + "/api/onboarding/users",
            json=user | {"client_id": client, "language": "de"},
        ) as response:
            code = (await response.json())["auth_code"]
        form = {"client_id": client, "grant_type": "authorization_code", "code": code}
        async with session.post(HA_URL + "/auth/token", data=form) as response:
            access = (await response.json())["access_token"]
        control = HomeAssistantControl(session, access)
        token = await control.command(
            "auth/long_lived_access_token", client_name="tests", lifespan=30
        )
        if token_file:
            with open(token_file, "w") as file:
                file.write(token)
    return HomeAssistantControl(session, token)


@pytest_asyncio.fixture(scope="session")
async def influx(session):
    control = InfluxControl(session)
    await control.query(f'DROP DATABASE "{DATABASE}"')
    return control


@pytest_asyncio.fixture(scope="session")
async def app(session, ha, influx, tmp_path_factory):
    cables = Cable(HA_URL + ""), Cable(INFLUX_URL)
    for cable in cables:
        await cable.plug()
    app = App(session, tmp_path_factory.mktemp("data"), ha.token, *cables)
    try:
        await app.start()
        yield app
    finally:
        if app.process.returncode is None:
            await app.stop()
        print((app.folder / "app.log").read_text())
