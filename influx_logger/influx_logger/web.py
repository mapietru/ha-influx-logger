"""HTTP API and pages, reached through the ingress of Home Assistant."""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
import json
import logging
from pathlib import Path
from typing import Any

from aiohttp import web

from .ha import HomeAssistantError
from .influx_v1 import InfluxError
from .service import LIST_LIMIT, InvalidSettings, NotPossible, Service

_LOGGER = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
SERVICE = web.AppKey("service", Service)
type Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

routes = web.RouteTableDef()


def _guard(allowed: str | None) -> Any:
    @web.middleware
    async def middleware(request: web.Request, handler: Handler) -> web.StreamResponse:
        # Home Assistant checks the login, so only its ingress may connect
        if allowed and request.remote != allowed:
            raise web.HTTPForbidden
        # A foreign page can't send JSON without permission of this server
        if request.method != "GET" and request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType
        try:
            response = await handler(request)
        except (NotPossible, InvalidSettings) as err:
            return web.json_response({"error": str(err)}, status=400)
        except InfluxError as err:
            return web.json_response({"error": f"InfluxDB: {err}"}, status=502)
        except HomeAssistantError as err:
            return web.json_response({"error": f"Home Assistant: {err}"}, status=502)
        except (KeyError, TypeError, ValueError) as err:
            _LOGGER.warning("Invalid request %s: %r", request.path, err)
            return web.json_response({"error": "Ungültige Anfrage."}, status=400)
        response.headers["Cache-Control"] = "no-cache"
        return response

    return middleware


def _json(data: Any = None) -> web.Response:
    response = web.json_response(
        data if data is not None else {"ok": True},
        dumps=lambda x: json.dumps(x, ensure_ascii=False),
    )
    response.enable_compression()
    return response


def _nanoseconds(start: Any, end: Any) -> tuple[int, int]:
    """Range in milliseconds, the last one belongs to it as a whole."""
    return int(start) * 1_000_000, int(end) * 1_000_000 + 999_999


@routes.get("/")
async def _index(_: web.Request) -> web.StreamResponse:
    return web.FileResponse(STATIC / "index.html")


@routes.get("/api/status")
async def _status(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE].status())


@routes.get("/api/entities")
async def _entities(request: web.Request) -> web.Response:
    opened = request.query.get("open", "")
    return _json(
        request.app[SERVICE].entities(None if opened == "all" else set(opened.split(",")))
    )


@routes.post("/api/entities/{id}/attribute")
async def _attribute(request: web.Request) -> web.Response:
    data = await request.json()
    request.app[SERVICE].set_attribute(
        request.match_info["id"], str(data["name"]), bool(data["on"])
    )
    return _json()


@routes.get("/api/entities/{id}/numbers")
async def _stored_numbers(request: web.Request) -> web.Response:
    return _json(await request.app[SERVICE].stored_numbers(request.match_info["id"]))


@routes.post("/api/entities/{id}/numbers")
async def _rewrite_numbers(request: web.Request) -> web.Response:
    return _json(await request.app[SERVICE].rewrite_numbers(request.match_info["id"]))


@routes.get("/api/numbers")
async def _proposals(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE].number_proposals())


@routes.post("/api/numbers")
async def _adopt_proposals(request: web.Request) -> web.Response:
    data = await request.json()
    return _json(
        await request.app[SERVICE].adopt_proposals(
            [str(x) for x in data["ids"]], bool(data.get("stored"))
        )
    )


@routes.get("/api/database")
async def _database(request: web.Request) -> web.Response:
    return _json(await request.app[SERVICE].database())


@routes.get("/api/entities/{id}")
async def _entity(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE].entity(request.match_info["id"]))


@routes.put("/api/entities/{id}")
async def _update_entity(request: web.Request) -> web.Response:
    service, entity_id = request.app[SERVICE], request.match_info["id"]
    service.update_entity(entity_id, await request.json())
    return _json(service.entity(entity_id))


@routes.post("/api/entities/{id}/enabled")
async def _enabled(request: web.Request) -> web.Response:
    on = (await request.json())["on"]
    if not isinstance(on, bool):
        raise ValueError(on)
    await request.app[SERVICE].set_enabled(request.match_info["id"], on)
    return _json()


@routes.post("/api/entities/{id}/rename")
async def _rename(request: web.Request) -> web.Response:
    keep = (await request.json())["keep"]
    request.app[SERVICE].resolve_rename(request.match_info["id"], bool(keep))
    return _json()


@routes.get("/api/entities/{id}/values")
async def _values(request: web.Request) -> web.Response:
    query = request.query
    mark = None
    if "mark_from" in query:
        mark = _nanoseconds(query["mark_from"], query["mark_to"])
    return _json(
        await request.app[SERVICE].values(
            request.match_info["id"],
            *_nanoseconds(query["from"], query["to"]),
            field=query.get("field", ""),
            mark=mark,
            limit=int(query.get("limit", LIST_LIMIT)),
            everything=query.get("all") == "1",
        )
    )


@routes.get("/api/entities/{id}/history")
async def _history_preview(request: web.Request) -> web.Response:
    service, entity_id = request.app[SERVICE], request.match_info["id"]
    return _json(await service.adopt_history(entity_id, write=False))


@routes.post("/api/entities/{id}/history")
async def _history_adopt(request: web.Request) -> web.Response:
    service, entity_id = request.app[SERVICE], request.match_info["id"]
    return _json(await service.adopt_history(entity_id, write=True))


@routes.post("/api/entities/{id}/delete")
async def _delete(request: web.Request) -> web.Response:
    service, entity_id = request.app[SERVICE], request.match_info["id"]
    data = await request.json()
    field = str(data.get("field") or "")
    if "points" in data:
        targets = [(int(p["time"]), dict(p["tags"])) for p in data["points"]]
        return _json(await service.delete_points(entity_id, targets, field))
    start, end = _nanoseconds(data["from"], data["to"])
    return _json(await service.delete_range(entity_id, start, end, field))


@routes.post("/api/entities/{id}/correct")
async def _correct(request: web.Request) -> web.Response:
    data = await request.json()
    await request.app[SERVICE].correct(
        request.match_info["id"],
        int(data["time"]),
        data["tags"],
        {str(field): str(text) for field, text in data["values"].items()},
    )
    return _json()


@routes.post("/api/entities/{id}/undo")
async def _undo(request: web.Request) -> web.Response:
    data = await request.json()
    return _json(
        await request.app[SERVICE].undo(request.match_info["id"], str(data["entry"]))
    )


@routes.post("/api/enable-list")
async def _enable_list(request: web.Request) -> web.Response:
    text = (await request.json())["text"]
    return _json(await request.app[SERVICE].enable_list(str(text)))


@routes.get("/api/settings")
async def _settings(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE].global_settings())


@routes.put("/api/settings/defaults")
async def _defaults(request: web.Request) -> web.Response:
    request.app[SERVICE].update_defaults(await request.json())
    return _json()


@routes.put("/api/settings/label")
async def _label(request: web.Request) -> web.Response:
    await request.app[SERVICE].update_label(str((await request.json())["label"]))
    return _json()


@routes.put("/api/settings/connection")
async def _connection(request: web.Request) -> web.Response:
    await request.app[SERVICE].update_connection(await request.json())
    return _json()


@routes.post("/api/settings/connection/test")
async def _test(request: web.Request) -> web.Response:
    data = await request.json()
    return _json(
        await request.app[SERVICE].test_connection(data, create=bool(data.get("create")))
    )


@routes.get("/api/activity")
async def _activity(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE].activity())


@routes.get("/api/sparks")
async def _sparks(request: web.Request) -> web.Response:
    return _json(await request.app[SERVICE].sparks())


@routes.get("/api/held")
async def _held(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE].held.items)


@routes.post("/api/held")
async def _decide(request: web.Request) -> web.Response:
    data = await request.json()
    ids = [str(x) for x in data["ids"]]
    return _json(await request.app[SERVICE].decide(ids, bool(data["write"])))


@routes.get("/api/journal")
async def _journal(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE].journal.everything())


@routes.get("/api/sizes")
async def _sizes(request: web.Request) -> web.Response:
    return _json(await request.app[SERVICE].largest())


@routes.post("/api/sizes")
async def _recount(request: web.Request) -> web.Response:
    return _json(await request.app[SERVICE].largest(recount=True))


@routes.get("/api/measurements")
async def _measurements(request: web.Request) -> web.Response:
    return _json(await request.app[SERVICE].care.measurements())


@routes.post("/api/measurements/keep")
async def _keep(request: web.Request) -> web.Response:
    data = await request.json()
    request.app[SERVICE].care.keep(str(data["name"]), bool(data["on"]))
    return _json()


@routes.post("/api/compare")
async def _compare(request: web.Request) -> web.Response:
    return _json(await request.app[SERVICE].care.compare(await request.json()))


@routes.get("/api/statistics")
async def _statistics(request: web.Request) -> web.Response:
    return _json(await request.app[SERVICE].care.statistics())


@routes.post("/api/explore")
async def _explore(request: web.Request) -> web.Response:
    return _json(await request.app[SERVICE].care.explore(await request.json()))


@routes.post("/api/upload")
async def _receive(request: web.Request) -> web.Response:
    data = await request.json()
    content = base64.b64decode(data["data"], validate=True)
    return _json(
        request.app[SERVICE].care.receive(str(data["id"]), content, bool(data["first"]))
    )


@routes.get("/api/job")
async def _job(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE].care.list())


@routes.post("/api/job")
async def _start_job(request: web.Request) -> web.Response:
    return _json({"job": await request.app[SERVICE].care.start(await request.json())})


@routes.post("/api/job/preview")
async def _preview(request: web.Request) -> web.Response:
    return _json(await request.app[SERVICE].care.preview(await request.json()))


@routes.post("/api/job/cancel")
async def _cancel(request: web.Request) -> web.Response:
    data = await request.json() if request.can_read_body else {}
    request.app[SERVICE].care.cancel(data.get("id"))
    return _json()


@routes.get("/api/condense")
async def _condense_rules(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE].care.condense_rules())


@routes.post("/api/condense/stop")
async def _condense_stop(request: web.Request) -> web.Response:
    data = await request.json()
    request.app[SERVICE].care.remove_rule(data.get("id"))
    return _json()


def create_app(service: Service, allowed_remote: str | None) -> web.Application:
    """Build the web application."""
    app = web.Application(
        middlewares=[_guard(allowed_remote)], client_max_size=4 * 1024 * 1024
    )
    app[SERVICE] = service
    app.add_routes(routes)
    app.router.add_static("/static", STATIC)
    return app
