"""The Client API's files paths that are unavailable in this build.

Included after ``session_routes``, which answers the add of a file: every other
method and path under ``/sessions/{session_id}/files`` answers 503 with the Client
API's error body. The route reads nothing and checks no client token or sign-in.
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


for _path in (
    "/sessions/{session_id}/files",
    "/sessions/{session_id}/files/{rest:path}",
):
    router.add_api_route(
        _path, steps_unavailable, methods=_METHODS, include_in_schema=False
    )


mark_declared_owner(router, __name__)
