"""Application factory: one place that assembles middleware, routers and lifecycle."""
from __future__ import annotations

from app.compression import JsonCompression

from app import child_env

import asyncio
import logging
import os
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute
from starlette.middleware.sessions import SessionMiddleware

from . import acceleration, api, credentials, db_health, network, request_guards, search_audit
from .bulk_add import BulkAddRunner
from .api import web_interface
from .backup import BackupManager
from .detection import DetectionManager
from .live_hub import LiveHub
from .live_ready import LiveReadyKeeper
from .exports import ExportManager
from .heartbeat import HeartbeatManager
from .recording import RecordingManager
from .push import PushManager
from .footage_chain import FootageChainManager
from .capabilities import CapabilityManager
from .hardening import HardeningManager
from .self_test import SelfTestManager
from .ptz import PtzTourManager
from .ptz_tracking import PtzTrackingManager
from .camera_health import HealthManager
from .external_events import ExternalEventManager
from .console import ConsoleManager
from .failover import FailoverManager
from .tiering import TieringManager
from .home_assistant import HomeAssistantManager
from .digests import DigestManager
from .rule_actions import RuleActionManager
from .rules import RulesManager
from .routes import all_routes
from .principal import COOKIE_NAME, CurrentUser, current_user, depends_on, scope_for, secure_cookie
from .store import initialize
from . import updates
from .version import APP_VERSION
from .webhooks import WebhookManager
from .workers import liveness, supervised
from .workers.control import BackupClient, DetectionClient, ExportClient, RecorderClient, RulesClient

logger = logging.getLogger(__name__)


STARTUP_ORDER = (
    ("exports", ExportManager),
    ("webhooks", WebhookManager),
    ("push", PushManager),
    ("rule_actions", RuleActionManager),
    ("digests", DigestManager),
    ("camera_health", HealthManager),
    ("external_events", ExternalEventManager),
    ("home_assistant", HomeAssistantManager),
    ("console", ConsoleManager),
    ("ptz_tours", PtzTourManager),
    ("ptz_tracking", PtzTrackingManager),
    ("footage_chain", FootageChainManager),
    ("self_test", SelfTestManager),
    ("hardening", HardeningManager),
    ("capabilities", CapabilityManager),
    ("heartbeat", HeartbeatManager),
    ("failover", FailoverManager),
    ("tiering", TieringManager),
    ("recorders", RecordingManager),
    ("detectors", DetectionManager),
    ("rules", RulesManager),
    ("backups", BackupManager),
)
# Detection reads recorder state, and recording should outlive everything else.
SHUTDOWN_ORDER = ("backups", "rules", "detectors", "exports", "capabilities", "hardening", "self_test", "footage_chain", "ptz_tracking", "ptz_tours", "console", "home_assistant", "external_events", "camera_health", "digests", "rule_actions", "push", "webhooks", "failover", "tiering", "heartbeat", "recorders")



_IMPORTED_AT = time.monotonic()


def _process_seconds() -> float:
    """How long this process has been running, from the system's record of when it started (its imports included); failing that, since this module loaded."""
    try:
        start_ticks = int(Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19])
        return float(Path("/proc/uptime").read_text().split()[0]) - start_ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return time.monotonic() - _IMPORTED_AT


def _log_ready() -> None:
    """One line when the web interface starts answering, with how long that took: Docker's health check allows a set time for it (#418).
    Written to uvicorn's server log, beside its "Application startup complete": the web worker's log shows that one, not this module's."""
    logger = logging.getLogger("uvicorn.error")
    since_process = _process_seconds()
    try:
        since_nvr = time.time() - float(os.environ["NVR_STARTED_AT"])
    except (KeyError, ValueError):
        logger.info("The web interface is answering, %.1f s after its process started", since_process)
        return
    logger.info("The web interface is answering, %.1f s after the NVR started (%.1f s after its process started)", since_nvr, since_process)

def create_app(*, start_workers: bool = True) -> FastAPI:
    """Build the web application.

    Configuration (database, recordings, key and identity settings) comes from the
    environment, so tests isolate an instance by pointing those variables at
    temporary paths before entering its lifespan. ``start_workers=False`` serves the
    API without recording, export, webhook, heartbeat, detection or rules loops. Under the
    supervisor (``NVR_SUPERVISED=1``) all of that runs in separate worker
    processes and the web process reaches them through control-channel clients.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        os.umask(0o077)
        initialize()
        credentials.report_at_start()
        updates.note_start()
        started = {}
        heartbeat = None
        app.state.live_hub = LiveHub()
        keeper = LiveReadyKeeper(app.state.live_hub)
        app.state.live_ready = keeper
        # Bulk camera adding is a job kept in the database and worked through here, where the recorder client is.
        app.state.bulk_add = BulkAddRunner(lambda: getattr(app.state, "recorders", None))
        # Which graphics acceleration works here is found out in the background, so starting is not held up by test encodes.
        app.state.acceleration_probe = asyncio.create_task(asyncio.to_thread(acceleration.refresh), name="acceleration-probe")
        try:
            if start_workers and supervised():
                # Background work runs in supervised worker processes; the web
                # process only nudges them.
                app.state.recorders = RecorderClient()
                app.state.exports = ExportClient()
                app.state.detectors = DetectionClient()
                app.state.rules = RulesClient()
                app.state.backups = BackupClient()
            elif start_workers:
                for name, factory in STARTUP_ORDER:
                    manager = factory()
                    setattr(app.state, name, manager)
                    await manager.start()
                    started[name] = manager
            if supervised():
                heartbeat = asyncio.create_task(liveness.heartbeat_forever("web"), name="web-heartbeat")
            if start_workers:
                # The live streams are shared in this process, so this is where they are held ready, supervised or not.
                await keeper.start()
                await app.state.bulk_add.start()
            _log_ready()
            yield
        finally:
            # Searches are written to the security log on a thread of their own, after they have answered (#519). One still waiting when
            # the application stops was lost, and in tests it was written a moment later into a folder already being removed.
            try:
                await asyncio.to_thread(search_audit.flush)
            except Exception:  # noqa: BLE001 - stopping goes on; the writer says what it could not write
                logging.getLogger("nvr.search_audit").warning("Searches still being written to the security log were not waited for at shutdown")
            await app.state.bulk_add.stop()
            await keeper.stop()
            await app.state.live_hub.close()
            if heartbeat:
                heartbeat.cancel()
            for name in SHUTDOWN_ORDER:
                if name in started:
                    await started[name].stop()

    # The schema is served below to signed-in callers only; no interactive docs pages (#273).
    app = FastAPI(title="Workplace NVR", version=APP_VERSION, lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)

    @app.exception_handler(RequestValidationError)
    async def validation_failed(_: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default echoes the submitted value ("input"), which may be a password,
        # an action's secret URL or a token. Say what is wrong and where, never what was sent.
        detail = [{key: error[key] for key in ("type", "loc", "msg") if key in error} for error in exc.errors()]
        return JSONResponse(status_code=422, content={"detail": jsonable_encoder(detail)})

    damaged_logged = {"at": 0.0}

    @app.exception_handler(credentials.CredentialKeyMissing)
    async def credential_key_missing(_: Request, exc: credentials.CredentialKeyMissing) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(sqlite3.DatabaseError)
    async def database_failed(_: Request, exc: sqlite3.DatabaseError) -> JSONResponse:
        if not db_health.is_damage(exc):
            raise exc  # A busy database, a constraint or a bug keeps its usual 500 and traceback
        if time.monotonic() - damaged_logged["at"] > 60:  # One line a minute, not one per request
            damaged_logged["at"] = time.monotonic()
            await asyncio.to_thread(db_health.report_damage, exc, "web request")  # The health check fails from now on (#453)
            logger.error("A request failed because the database file is damaged (%s). %s", exc, db_health.ADVICE)
        return JSONResponse(status_code=503, content={"detail": "The NVR's database is damaged. Ask an administrator to check the server log; nothing has been deleted."})

    @app.middleware("http")
    async def keep_nothing_on_the_phone(request: Request, call_next):
        # The native app (its user agent says so) keeps no page, picture or footage beyond what is on screen: nothing it fetches may be cached.
        response = await call_next(request)
        if "NVRApp/" in request.headers.get("user-agent", ""):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.middleware("http")
    async def prevent_api_caching(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/") and "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"
        return response

    app.add_middleware(
        SessionMiddleware,
        secret_key=child_env.secret("NVR_OIDC_SESSION_SECRET") or secrets.token_urlsafe(48),  # Or NVR_OIDC_SESSION_SECRET_FILE (#547)
        same_site="lax",
        https_only=secure_cookie(),
        session_cookie="nvr_oidc_flow",
        max_age=600,
    )
    app.add_middleware(request_guards.SameOriginMiddleware)  # Inside the trusted-proxy step: it compares with the host that step reports
    app.add_middleware(network.TrustedProxyMiddleware)  # Everything below sees the scheme and host a trusted proxy reports
    app.add_middleware(JsonCompression)  # JSON answers to GETs, compressed for a browser that accepts it (#537): sees every answer the app makes
    app.add_middleware(request_guards.RequestSizeLimitMiddleware)  # Outermost: an oversized body is refused before anything reads it
    for router in api.ROUTERS:
        app.include_router(router)

    @app.get("/openapi.json", include_in_schema=False)
    def openapi_document(_: CurrentUser) -> dict[str, object]:
        """The API map, with the scope each operation needs: for a signed-in person or a token with the read scope, never anonymously."""
        return app.openapi()

    # Last: the interface's client-route catch-all must never shadow an API route.
    app.include_router(web_interface.router)
    app.openapi = lambda: _openapi_with_scopes(app)
    return app


def _openapi_with_scopes(app: FastAPI) -> dict[str, object]:
    """Publish how each operation is authorized: session cookie or a scoped API token."""
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
    schema.setdefault("components", {})["securitySchemes"] = {
        "session": {"type": "apiKey", "in": "cookie", "name": COOKIE_NAME},
        "apiToken": {
            "type": "http",
            "scheme": "bearer",
            "description": "Scoped API token created by an administrator. Scopes: read, media, export, metrics, admin (admin implies all).",
        },
    }
    for route in all_routes(app):
        if not isinstance(route, APIRoute) or not route.include_in_schema or not depends_on(route.dependant, current_user):
            continue
        for method in route.methods:
            operation = schema["paths"][route.path_format][method.lower()]
            scope = scope_for(route, method)
            operation["x-required-scope"] = scope
            operation["security"] = [{"session": []}, {"apiToken": [scope]}]
            note = f"Requires a signed-in session or an API token with the `{scope}` scope."
            operation["description"] = f"{operation['description']}\n\n{note}" if operation.get("description") else note
    app.openapi_schema = schema
    return schema
