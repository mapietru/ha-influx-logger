"""HTTP API and pages, reached through the ingress of Home Assistant."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import json
import logging
from pathlib import Path
from typing import Any

from aiohttp import web

from .ha import HomeAssistantError
from .influx_v1 import InfluxError
from .service import InvalidSettings, NotPossible, Service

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


@routes.get("/")
async def _index(_: web.Request) -> web.StreamResponse:
    return web.FileResponse(STATIC / "index.html")


@routes.get("/api/status")
async def _status(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE].status())


@routes.get("/api/entities")
async def _entities(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE].entities())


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
    start, end = int(request.query["from"]), int(request.query["to"])
    return _json(
        await request.app[SERVICE].values(
            request.match_info["id"], start * 1_000_000, end * 1_000_000 + 999_999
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
    if "points" in data:
        targets = [(int(p["time"]), dict(p["tags"])) for p in data["points"]]
        return _json(await service.delete_points(entity_id, targets))
    start, end = int(data["from"]) * 1_000_000, int(data["to"]) * 1_000_000 + 999_999
    return _json(await service.delete_range(entity_id, start, end))


@routes.post("/api/entities/{id}/correct")
async def _correct(request: web.Request) -> web.Response:
    data = await request.json()
    await request.app[SERVICE].correct(
        request.match_info["id"], int(data["time"]), data["tags"], str(data["value"])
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


def create_app(service: Service, allowed_remote: str | None) -> web.Application:
    """Build the web application."""
    app = web.Application(middlewares=[_guard(allowed_remote)])
    app[SERVICE] = service
    app.add_routes(routes)
    app.router.add_static("/static", STATIC)
    return app
