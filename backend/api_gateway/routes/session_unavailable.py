"""The Client API's ``/sessions`` paths that are unavailable in this build.

Included after ``session_routes``: every method and path under ``/sessions``
that it does not serve (close, delete, cancel, and the question answers)
answers 503 with the Client API's error body. The route reads nothing and checks no client token or
sign-in. The middleware in ``main.py`` still answers first: 413 over a body
limit and, on the send, pass-on, reply and files paths, 401 for a missing or
bad client token and 429 at the concurrency limit.
"""

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from api_gateway.registry import mark_declared_owner

UNAVAILABLE_CODE = "step_path_unavailable"
UNAVAILABLE_MESSAGE = "Steps are unavailable in this build."
_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]

router = APIRouter()


async def steps_unavailable() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": {"code": UNAVAILABLE_CODE, "message": UNAVAILABLE_MESSAGE}},
    )


for _path in ("/sessions", "/sessions/{rest:path}"):
    router.add_api_route(
        _path, steps_unavailable, methods=_METHODS, include_in_schema=False
    )


mark_declared_owner(router, __name__)
