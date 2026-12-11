# ruff: noqa: I001

import re
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

# Logging must be configured before importing application runtime modules.
from common.observability.bootstrap import settings as _logging_settings  # noqa: F401
from common.config.loader import settings

import api_gateway
from api_gateway.client_token import client_token_refusal
from api_gateway.cross_site import CrossSiteCheckMiddleware
from api_gateway.trusted_host import TrustedHostMiddleware, trusted_origins
from api_gateway.errors import (
    provider_not_configured_handler,
    settings_request_error_handler,
    setup_request_error_handler,
)
from common.protocols import HealthCheck
from common.middleware.request_concurrency import RequestConcurrencyLimitMiddleware
from common.middleware.request_logging import RequestLoggingMiddleware
from common.middleware.request_path import ControlCharacterPathMiddleware
from common.middleware.request_size import RequestBodyLimitMiddleware
from instance_settings import SettingsRequestError
from llm_gateway.errors import ProviderNotConfigured
from llm_gateway.setup_api import SetupRequestError
from session.events import StreamSlots
from container import (
    create_application_runtime,
    create_health_check_service,
    log_startup_completed,
    shutdown_runtime,
    startup_runtime,
    validate_runtime_bindings,
)

# A send returns its receipt without waiting for the Run, so a slot is held
# only while the body arrives and the send's store work runs. The pool bounds
# requests in flight at one moment: a client may send its parallel steps
# together, and every client of the instance shares the pool.
SESSION_MESSAGE_MAX_BYTES = 64 * 1024
SESSION_MESSAGE_MAX_CONCURRENT = 16
# A client adds a file of up to 5 MiB, as the chat upload does; the body
# limit also bounds the multipart framing. Any client token (or none, when the
# owner allows it) may add files, so the adds of the whole instance share one
# small pool.
SESSION_FILE_MAX_BODY_BYTES = 6 * 1024 * 1024
# Each add reads up to 5 MiB into memory, so adds keep a smaller pool.
SESSION_FILE_MAX_CONCURRENT = 4
# A pass on holds its request for a pass; it gets its own pool so a send is
# never refused because of it.
SESSION_PASS_ON_MAX_CONCURRENT = SESSION_MESSAGE_MAX_CONCURRENT
# The answer route's largest valid body: 100 items of 100 choice ids of up to
# 256 characters plus 1,000 characters of Other, at 12 bytes per character,
# plus framing.
SESSION_ANSWER_MAX_BYTES = 32 * 1024 * 1024
# The reply route's largest valid body: 10,000 characters at up to 12 bytes
# each, plus framing. A reply holds its slot only for the gate and the commit;
# it gets its own pool so a send or a pass on is never refused because of it.
SESSION_REPLY_MAX_BYTES = 128 * 1024
SESSION_REPLY_MAX_CONCURRENT = 16
# A Session's event streams belong to its one client: a fifth ends the oldest.
# The instance's streams belong to many Sessions: past the limit, refuse.
SESSION_EVENTS_MAX_PER_SESSION = 4
SESSION_EVENTS_MAX_STREAMS = 256
# Remote Agents post A2A push notifications without a user session; admission
# bounds how many bodies one worker reads at once.
A2A_PUSH_MAX_CONCURRENT = 8


class _RequestLoggingFastAPI(FastAPI):
    """Keep request correlation outside Starlette's server-error middleware.

    The path check sits just inside the request log, so it runs before every
    other check and route, and its refusal is still logged.
    """

    def build_middleware_stack(self):
        return RequestLoggingMiddleware(
            ControlCharacterPathMiddleware(super().build_middleware_stack())
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    runtime = create_application_runtime(settings)
    try:
        await startup_runtime(app, runtime)
        validate_runtime_bindings(app, runtime)
        log_startup_completed(app, runtime)
        yield
    finally:
        await shutdown_runtime(app, runtime)


def compute_health_status(
    *,
    delivery_pubsub_connected: bool,
    eventing_connected: bool = True,
    delivery_kv_connected: bool,
    redis_runtime_connected: bool,
    redis_url: str,
    agent_search_index_ready: bool = False,
) -> dict:
    redis_expected = bool(redis_url)
    redis_degraded = redis_expected and not (
        delivery_pubsub_connected
        and eventing_connected
        and delivery_kv_connected
        and redis_runtime_connected
    )
    degraded = redis_degraded or not agent_search_index_ready
    return {
        "body": {
            "status": "degraded" if degraded else "ok",
            "delivery_pubsub_connected": delivery_pubsub_connected,
            "eventing_connected": eventing_connected,
            "delivery_kv_connected": delivery_kv_connected,
            "redis_runtime_connected": redis_runtime_connected,
            "redis_expected": redis_expected,
            "broker_connected": delivery_pubsub_connected,
            "broker_expected": redis_expected,
            "redis_service_connected": redis_runtime_connected,
            "agent_search_index_ready": agent_search_index_ready,
        },
        "status_code": 503 if degraded else 200,
    }


health_check_service = create_health_check_service(
    redis_url=settings.redis_url,
    compute_health_status=compute_health_status,
)


def get_health_check() -> HealthCheck:
    return health_check_service


def create_app(
    platform_facade_factory=None,
    agent_rate_limiter_factory=None,
    extra_routes=None,
    llm_turn_gateway=None,
    orchestrator_origin=None,
) -> FastAPI:
    app = _RequestLoggingFastAPI(
        lifespan=lifespan,
        title="Multi-Agent AI System",
    )

    app.state.platform_facade_factory = platform_facade_factory
    app.state.agent_rate_limiter_factory = agent_rate_limiter_factory
    # Test seams for the bundled orchestrator: the gateway under its model
    # runtime only, and the Client API's address. Production passes neither.
    app.state.llm_turn_gateway = llm_turn_gateway
    app.state.orchestrator_origin = orchestrator_origin
    app.state.session_event_slots = StreamSlots(
        per_session=SESSION_EVENTS_MAX_PER_SESSION,
        per_instance=SESSION_EVENTS_MAX_STREAMS,
    )
    app.add_exception_handler(ProviderNotConfigured, provider_not_configured_handler)
    app.add_exception_handler(SetupRequestError, setup_request_error_handler)
    app.add_exception_handler(SettingsRequestError, settings_request_error_handler)

    # Added before CORS, which makes it the inner one: a refusal still carries
    # the CORS headers of an allowed origin.
    app.add_middleware(CrossSiteCheckMiddleware, api_prefix=settings.api_prefix)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.frontend_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-API-Key",
            "Cache-Control",
            "sentry-trace",
            "baggage",
            "X-Request-ID",
        ],
        expose_headers=["X-Request-ID"],
    )
    app.add_middleware(
        RequestBodyLimitMiddleware,
        path=f"{settings.api_prefix}/files/upload",
        max_bytes=6 * 1024 * 1024,
    )

    for path, limit in (
        ("chat/completions", 1024 * 1024),
        ("images/generations", 128 * 1024),
        ("images/edits", 10 * 1024 * 1024),
    ):
        app.add_middleware(
            RequestBodyLimitMiddleware,
            path=f"{settings.api_prefix}/internal/llm/{path}",
            max_bytes=limit,
        )

    app.add_middleware(
        RequestBodyLimitMiddleware,
        path=f"{settings.api_prefix}/sessions/messages",
        method="POST",
        max_bytes=SESSION_MESSAGE_MAX_BYTES,
    )
    # The open holds no request open, so it needs no concurrency limit.
    app.add_middleware(
        RequestBodyLimitMiddleware,
        path=f"{settings.api_prefix}/sessions",
        method="POST",
        max_bytes=SESSION_MESSAGE_MAX_BYTES,
    )
    app.add_middleware(
        RequestBodyLimitMiddleware,
        path=f"{settings.api_prefix}/sessions",
        path_pattern=(
            rf"^{re.escape(settings.api_prefix)}/sessions/[^/]+/questions/"
            r"[^/]+/pass-on$"
        ),
        method="POST",
        max_bytes=SESSION_MESSAGE_MAX_BYTES,
    )
    app.add_middleware(
        RequestBodyLimitMiddleware,
        path=f"{settings.api_prefix}/sessions",
        path_pattern=(
            rf"^{re.escape(settings.api_prefix)}/sessions/[^/]+/questions/"
            r"[^/]+/answer$"
        ),
        method="POST",
        max_bytes=SESSION_ANSWER_MAX_BYTES,
    )
    session_reply = (
        rf"^{re.escape(settings.api_prefix)}/sessions/[^/]+/questions/[^/]+/reply$"
    )
    app.add_middleware(
        RequestBodyLimitMiddleware,
        path=f"{settings.api_prefix}/sessions",
        path_pattern=session_reply,
        method="POST",
        max_bytes=SESSION_REPLY_MAX_BYTES,
    )
    session_files = rf"^{re.escape(settings.api_prefix)}/sessions/[^/]+/files$"
    app.add_middleware(
        RequestBodyLimitMiddleware,
        path=f"{settings.api_prefix}/sessions",
        path_pattern=session_files,
        method="POST",
        max_bytes=SESSION_FILE_MAX_BODY_BYTES,
    )
    # Added last so admission also bounds requests still receiving their body.
    # A Client API pool admits only a request whose client token passes, so a
    # request without one never holds a slot.
    app.add_middleware(
        RequestConcurrencyLimitMiddleware,
        path=f"{settings.api_prefix}/sessions/messages",
        max_concurrent=SESSION_MESSAGE_MAX_CONCURRENT,
        check=client_token_refusal,
    )
    app.add_middleware(
        RequestConcurrencyLimitMiddleware,
        path=f"{settings.api_prefix}/sessions",
        path_pattern=(
            rf"^{re.escape(settings.api_prefix)}/sessions/[^/]+/questions/"
            r"[^/]+/pass-on$"
        ),
        max_concurrent=SESSION_PASS_ON_MAX_CONCURRENT,
        check=client_token_refusal,
    )
    app.add_middleware(
        RequestConcurrencyLimitMiddleware,
        path=f"{settings.api_prefix}/sessions",
        path_pattern=session_reply,
        max_concurrent=SESSION_REPLY_MAX_CONCURRENT,
        check=client_token_refusal,
    )
    app.add_middleware(
        RequestConcurrencyLimitMiddleware,
        path=f"{settings.api_prefix}/sessions",
        path_pattern=session_files,
        max_concurrent=SESSION_FILE_MAX_CONCURRENT,
        check=client_token_refusal,
    )
    app.add_middleware(
        RequestConcurrencyLimitMiddleware,
        path=f"{settings.api_prefix}/a2a/push",
        max_concurrent=A2A_PUSH_MAX_CONCURRENT,
        include_subpaths=True,
    )
    # Added last, so the outermost added here (only the path check and the
    # request log wrap it): a request on a name this Hybro does not answer to
    # (DNS rebinding) is refused before anything reads it.
    app.add_middleware(TrustedHostMiddleware, origins=trusted_origins(settings))

    @app.get("/health")
    async def health_check(
        request: Request,
        health: HealthCheck = Depends(get_health_check),
    ):
        return await health.check(request)

    app.include_router(api_gateway.router, prefix=settings.api_prefix)

    if extra_routes:
        for router in extra_routes:
            app.include_router(router, prefix=settings.api_prefix)

    return app


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
        access_log=False,
        log_config=None,
        # An open event stream would otherwise hold a stop with no bound. The
        # image passes the same value (BACKEND_GRACEFUL_SHUTDOWN_SECONDS in
        # runtime_entrypoint.py).
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
