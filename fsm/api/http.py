"""HTTP API, served by Starlette.

``create_app(runtime)`` returns an ASGI app that starts and stops the runtime
with its lifespan. Every endpoint, with request and response examples, is in
docs/api.md.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import Any

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute

from fsm.adapters.serde import event_to_dict, microstep_to_dict, timers_to_list
from fsm.core import to_mermaid
from fsm.modules import ModuleError, UnknownMachine
from fsm.ports import LogRecord
from fsm.runtime import (
    CreateRejected,
    EventState,
    EventStatus,
    InstanceExists,
    InstanceView,
    MailboxFull,
    MigrationError,
    Runtime,
    ShuttingDown,
    UnknownInstance,
    UnknownRevision,
)

from .ws import subscribe

#: HTTP status for an event the instance refused, by reason (see DESIGN.md, "Errors").
REASON_STATUS = {
    "no_transition": 409,
    "conflict": 409,
    "unknown_instance": 404,
    "guards_failed": 422,
    "context_invalid": 422,
    "hook_error": 422,
    "too_many_microsteps": 422,
}


class BadRequest(HTTPException):
    def __init__(self, detail: str) -> None:
        super().__init__(400, detail)


# Encoding ------------------------------------------------------------------------------------------


def view_json(view: InstanceView) -> dict[str, Any]:
    return {
        "id": view.instance_id,
        "machine": view.machine_type,
        "version": view.machine_version,
        "revision": view.revision,
        "configuration": sorted(view.configuration),
        "context": dict(view.context),
        "allowed_events": sorted(view.allowed_events),
        "final": view.final,
        "timers": timers_to_list(view.timers),
    }


def status_json(status: EventStatus) -> dict[str, Any]:
    data: dict[str, Any] = {
        "event_id": status.event_id,
        "instance_id": status.instance_id,
        "event": status.event,
        "status": status.state.value,
        "revision": status.revision,
    }
    if status.reason is not None:
        data["reason"] = status.reason
    if status.detail is not None:
        data["detail"] = status.detail
    if status.duplicate:
        data["duplicate"] = True
    return data


def record_json(record: LogRecord) -> dict[str, Any]:
    data: dict[str, Any] = {
        "revision": record.revision,
        "event_id": record.event_id,
        "event": event_to_dict(record.event),
        "machine": record.machine_type,
        "version": record.machine_version,
        "microsteps": [microstep_to_dict(m) for m in record.microsteps],
    }
    if record.initial_context is not None:
        data["initial_context"] = dict(record.initial_context)
    if record.migration is not None:
        data["migration"] = {
            "from_version": record.migration.from_version,
            "configuration": sorted(record.migration.configuration),
            "context": dict(record.migration.context),
        }
    return data


def error(status: int, code: str, detail: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": code, "detail": detail, **extra}, status_code=status)


async def body(request: Request) -> Mapping[str, Any]:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise BadRequest(f"request body is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise BadRequest("request body must be a JSON object")
    return data


def field(data: Mapping[str, Any], name: str, kind: type | tuple[type, ...], default: Any = None) -> Any:
    value = data.get(name, default)
    if value is not None and not isinstance(value, kind) or isinstance(value, bool) and kind is int:
        names = kind.__name__ if isinstance(kind, type) else " or ".join(k.__name__ for k in kind)
        raise BadRequest(f"{name!r} must be {names}")
    return value


# Endpoints -------------------------------------------------------------------------------------------


def runtime_of(request: Request) -> Runtime:
    return request.app.state.runtime


async def list_machines(request: Request) -> Response:
    registry = runtime_of(request).registry
    return JSONResponse(
        [{"machine": t, "versions": versions, "latest": versions[-1]} for t, versions in registry.machines().items()]
    )


async def get_machine(request: Request) -> Response:
    registry = runtime_of(request).registry
    machine_type = request.path_params["machine"]
    raw_version = request.path_params["version"]
    if raw_version == "latest":
        version = None
    else:
        try:
            version = int(raw_version)
        except ValueError:
            raise BadRequest("version must be a number or 'latest'") from None
    definition = registry.get(machine_type, version)
    loaded = registry.loaded(definition.type, definition.version)
    return JSONResponse({
        "machine": definition.type,
        "version": definition.version,
        "source": str(loaded.source),
        "spec": loaded.spec,
        "mermaid": to_mermaid(definition),
    })


async def create_instance(request: Request) -> Response:
    data = await body(request)
    view = await runtime_of(request).create(
        request.path_params["machine"],
        instance_id=field(data, "id", str),
        context=field(data, "context", dict),
        version=field(data, "version", int),
    )
    return JSONResponse(view_json(view), status_code=201, headers={"Location": f"/instances/{view.instance_id}"})


async def get_instance(request: Request) -> Response:
    return JSONResponse(view_json(await runtime_of(request).get(request.path_params["instance"])))


async def send_event(request: Request) -> Response:
    runtime = runtime_of(request)
    instance_id = request.path_params["instance"]
    data = await body(request)
    name = field(data, "name", str)
    if not name:
        raise BadRequest("'name' is required")
    key = field(data, "idempotency_key", str) or request.headers.get("idempotency-key")
    wait = request.query_params.get("wait", "false").lower() in ("1", "true", "yes")
    try:
        timeout = float(request.query_params.get("timeout", "30"))
    except ValueError:
        raise BadRequest("timeout must be a number of seconds") from None

    status = await runtime.send(
        instance_id, name, field(data, "payload", dict, {}), idempotency_key=key, wait=wait, timeout=timeout
    )
    if status.duplicate:
        return JSONResponse(status_json(status), status_code=200)
    if not status.final:  # without ?wait, or the wait timed out
        return JSONResponse(status_json(status), status_code=202, headers={"Location": f"/events/{status.event_id}"})
    if status.state is EventState.FAILED:
        return JSONResponse(status_json(status), status_code=500)
    if status.state is EventState.REJECTED:
        return JSONResponse(status_json(status), status_code=REASON_STATUS.get(status.reason or "", 422))
    # Committed or ignored: include the instance. Its revision says whether
    # later events have already been processed on top of this one.
    return JSONResponse(status_json(status) | {"instance": view_json(await runtime.get(instance_id))})


async def get_event(request: Request) -> Response:
    status = runtime_of(request).event_status(request.path_params["event_id"])
    if status is None:
        return error(404, "unknown_event", "no such event, or its status is no longer kept")
    return JSONResponse(status_json(status))


async def get_history(request: Request) -> Response:
    records = await runtime_of(request).history(request.path_params["instance"])
    try:
        limit = int(request.query_params.get("limit", "100"))
    except ValueError:
        raise BadRequest("limit must be a number") from None
    return JSONResponse([record_json(r) for r in records[: max(limit, 0)]])


async def get_at_revision(request: Request) -> Response:
    view = await runtime_of(request).at_revision(request.path_params["instance"], request.path_params["revision"])
    return JSONResponse(view_json(view))


async def migrate_instance(request: Request) -> Response:
    data = await body(request)
    view = await runtime_of(request).migrate(request.path_params["instance"], field(data, "version", int))
    return JSONResponse(view_json(view))


async def reload_modules(request: Request) -> Response:
    report = runtime_of(request).registry.reload()
    return JSONResponse({
        "loaded": [{"machine": t, "version": v} for t, v in report.loaded],
        "unchanged": [{"machine": t, "version": v} for t, v in report.unchanged],
        "refused": [{"source": e.source, "problems": list(e.problems)} for e in report.refused],
    })


async def healthz(request: Request) -> Response:
    runtime = runtime_of(request)
    return JSONResponse({"status": "ok", "machines": len(runtime.registry), "live_instances": runtime.live_actors()})


async def metrics(request: Request) -> Response:
    runtime = runtime_of(request)
    if runtime.metrics is None:
        return PlainTextResponse("metrics are disabled\n", status_code=404)
    text, content_type = await runtime.metrics.render(runtime)
    return Response(text, media_type=content_type)


# Errors ------------------------------------------------------------------------------------------------


async def _not_found(request: Request, exc: Exception) -> Response:
    code = {UnknownInstance: "unknown_instance", UnknownMachine: "unknown_machine",
            UnknownRevision: "unknown_revision"}[type(exc)]
    return error(404, code, str(exc).strip("'\""))


async def _exists(request: Request, exc: Exception) -> Response:
    return error(409, "instance_exists", f"instance {exc} already exists")


async def _full(request: Request, exc: Exception) -> Response:
    response = error(429, "mailbox_full", f"instance {exc} has too many queued events; retry later")
    response.headers["Retry-After"] = "1"
    return response


async def _rejected(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, (CreateRejected, MigrationError))
    return error(422, exc.reason, exc.detail or "")


async def _stopping(request: Request, exc: Exception) -> Response:
    return error(503, "shutting_down", "the server is stopping")


async def _module_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, ModuleError)
    return error(409, "module_error", str(exc), problems=list(exc.problems))


async def _http_error(request: Request, exc: Exception) -> Response:
    assert isinstance(exc, HTTPException)
    code = "bad_request" if exc.status_code == 400 else "not_found" if exc.status_code == 404 else "http_error"
    return error(exc.status_code, code, str(exc.detail))


# App ---------------------------------------------------------------------------------------------------


def create_app(runtime: Runtime, *, manage_runtime: bool = True) -> Starlette:
    """The ASGI app. With ``manage_runtime`` the app's lifespan starts and stops the runtime."""

    @asynccontextmanager
    async def lifespan(app: Starlette):  # type: ignore[no-untyped-def]
        if manage_runtime:
            async with runtime:
                yield
        else:
            yield

    routes = [
        Route("/machines", list_machines, methods=["GET"]),
        Route("/machines/{machine}/instances", create_instance, methods=["POST"]),
        Route("/machines/{machine}/{version}", get_machine, methods=["GET"]),
        Route("/instances/{instance}", get_instance, methods=["GET"]),
        Route("/instances/{instance}/events", send_event, methods=["POST"]),
        Route("/instances/{instance}/history", get_history, methods=["GET"]),
        Route("/instances/{instance}/at/{revision:int}", get_at_revision, methods=["GET"]),
        Route("/instances/{instance}/migrate", migrate_instance, methods=["POST"]),
        Route("/events/{event_id}", get_event, methods=["GET"]),
        WebSocketRoute("/subscribe", subscribe),
        Route("/admin/reload", reload_modules, methods=["POST"]),
        Route("/healthz", healthz, methods=["GET"]),
        Route("/metrics", metrics, methods=["GET"]),
    ]
    handlers = {
        UnknownInstance: _not_found,
        UnknownMachine: _not_found,
        UnknownRevision: _not_found,
        InstanceExists: _exists,
        MailboxFull: _full,
        CreateRejected: _rejected,
        MigrationError: _rejected,
        ShuttingDown: _stopping,
        ModuleError: _module_error,
        HTTPException: _http_error,
    }
    app = Starlette(routes=routes, exception_handlers=handlers, lifespan=lifespan)  # type: ignore[arg-type]
    app.state.runtime = runtime
    return app
