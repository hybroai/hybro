"""The client-token check on the Client API.

Each Client API route takes ``get_request_client``. It resolves which client
sent the request and whose data it acts on:

- A request with ``Authorization: Bearer <token>`` is its client when the
  token is current. Any other ``Authorization`` value is refused, also while
  no token is required, so a revoked token never falls back to "No token".
- A request without the header is refused while a token is required (the
  owner's switch, stored by ``client``, read on each request). Else it
  is "No token", except when it carries an ``Origin`` that is not Hybro's own
  address: that is a web page making a browser send it, and it is refused.
- The owner it acts for is the owner account's identity
  (``OwnerAccount.acting_owner``). Until the account exists every request is
  refused, so nothing is recorded for an owner who does not exist yet.

The owner's routes never take this dependency, and a client token opens
nothing else.

The token part (``check_client_token``) also runs, as
``client_token_refusal``, before a send, answer or add-file request takes a
slot in its concurrency pool, so a request it refuses never holds one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, NoReturn, Protocol

from fastapi import Depends, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from starlette.responses import Response
from starlette.types import Scope

from account.protocols import NoAccount, OwnerAccount
from api_gateway.cross_site import from_own_address
from api_gateway.owner_session import OwnerAccountDependency, get_current_user
from client.protocols import (
    NO_TOKEN,
    ClientIdentity,
    ClientRegistry,
    Via,
    token_digest,
)
from common.auth import ClerkUser

# The MCP server sends this header with every backend call. Caddy removes it
# from requests that come in through the public port, so only a call from
# inside the image carries it. It decides nothing; the owner sees it as how a
# client connects.
VIA_HEADER = "x-hybro-via"

UNKNOWN_TOKEN_MESSAGE = (
    "The Authorization header does not carry a current client token of this "
    "Hybro: the token is unknown, revoked, or replaced by a rotation. Send a "
    "current client token, or no Authorization header."
)


@dataclass(frozen=True, slots=True)
class SessionOwner:
    """The instance owner a request acts for."""

    user_id: str
    name: str


class CallerCheck(Protocol):
    """Whether the caller's credential is still current; a long-lived
    response asks it again without keeping the credential."""

    async def __call__(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class ClientCaller:
    """The client of one Client API request, and the owner it acts for.

    ``token_hash`` is the digest of the request's token, ``None`` for "No
    token"; the raw token is never kept.
    """

    client: ClientIdentity
    owner: SessionOwner
    token_hash: str | None = None


def _refuse(
    status: int, code: str, message: str, *, challenge: bool = False
) -> NoReturn:
    raise HTTPException(
        status,
        detail={"code": code, "message": message},
        headers={"WWW-Authenticate": "Bearer"} if challenge else None,
    )


async def _acting_owner(account: OwnerAccount) -> SessionOwner:
    try:
        owner = await account.acting_owner()
    except NoAccount:
        _refuse(
            503,
            "no_account",
            "This Hybro has no owner account yet. Run `hybro` on its machine "
            "for the setup link, or `hybro owner create`.",
        )
    return SessionOwner(user_id=owner.user_id, name=owner.name)


async def get_signed_in_owner(
    user: Annotated[ClerkUser, Depends(get_current_user)],
) -> SessionOwner:
    """The signed-in owner. Clients act for the same identity, so the owner's
    routes see their data."""
    return SessionOwner(
        user_id=user.user_id, name=user.claims.get("name") or user.user_id
    )


SignedInOwnerDependency = Annotated[SessionOwner, Depends(get_signed_in_owner)]


def get_client_registry(request: Request) -> ClientRegistry:
    clients: ClientRegistry | None = getattr(request.app.state, "client_registry", None)
    if clients is None:
        _refuse(503, "clients_unavailable", "Clients are unavailable.")
    return clients


ClientRegistryDependency = Annotated[ClientRegistry, Depends(get_client_registry)]


def refuse_unset_requirement() -> NoReturn:
    """The switch is created at startup; without it nothing can read or change
    it, and the Client API requires a token."""
    _refuse(
        503,
        "token_requirement_unavailable",
        "The token requirement is not set up yet; restart Hybro.",
    )


def _bearer_token(header: str) -> str | None:
    scheme, _, token = header.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    return token


async def check_client_token(
    request: Request, clients: ClientRegistry
) -> tuple[ClientIdentity, str | None]:
    """The request's client and its token digest; raises the refusal."""
    header = request.headers.get("authorization")
    token_hash: str | None = None
    if header is not None:
        token = _bearer_token(header)
        via: Via = "mcp" if request.headers.get(VIA_HEADER) == "mcp" else "api"
        client = await clients.resolve(token, via=via) if token else None
        if client is None or token is None:
            _refuse(401, "unknown_client_token", UNKNOWN_TOKEN_MESSAGE, challenge=True)
        token_hash = token_digest(token)
    elif await clients.token_required():
        _refuse(
            401,
            "client_token_required",
            "This Hybro requires a client token: send it as "
            "Authorization: Bearer <token>.",
            challenge=True,
        )
    elif "origin" in request.headers and not from_own_address(request):
        _refuse(
            403,
            "cross_site_request",
            "A request without a client token must not come from another website.",
        )
    else:
        client = NO_TOKEN
    return client, token_hash


async def get_request_client(
    request: Request,
    clients: ClientRegistryDependency,
    account: OwnerAccountDependency,
) -> ClientCaller:
    client, token_hash = await check_client_token(request, clients)
    return ClientCaller(
        client=client, owner=await _acting_owner(account), token_hash=token_hash
    )


async def client_token_refusal(scope: Scope) -> Response | None:
    """Refuse, before a request takes a concurrency slot, what
    ``get_request_client`` would refuse for its token.

    It reads the headers only. The refusal is rendered by FastAPI's own
    handler, so it is the route's status, body and ``WWW-Authenticate``. The
    route checks the token again; the owner check stays there.
    """
    request = Request(scope)
    try:
        await check_client_token(request, get_client_registry(request))
    except HTTPException as exc:
        return await http_exception_handler(request, exc)
    return None


RequestClientDependency = Annotated[ClientCaller, Depends(get_request_client)]


async def require_client_token(caller: RequestClientDependency) -> None:
    """For a route that "No token" may not use, also while no token is required:
    all callers without one are one client, and would see each other's work."""
    if not caller.client.has_token:
        _refuse(
            401,
            "client_token_required",
            "Listing sessions needs a client token: send it as "
            "Authorization: Bearer <token>.",
            challenge=True,
        )


def get_caller_check(
    caller: RequestClientDependency, clients: ClientRegistryDependency
) -> CallerCheck:
    """Whether this request's caller is still current, asked again later by a
    long-lived response: the token by its digest, "No token" by the switch."""
    token_hash = caller.token_hash
    if not caller.client.has_token:

        async def no_token_allowed() -> bool:
            return not await clients.token_required()

        return no_token_allowed
    if token_hash is None:
        # A token client without its digest cannot be re-checked: refuse.
        async def unknown() -> bool:
            return False

        return unknown
    client_id = caller.client.client_id

    async def token_current() -> bool:
        return await clients.is_current(client_id, token_hash)

    return token_current


CallerCheckDependency = Annotated[CallerCheck, Depends(get_caller_check)]


__all__ = [
    "CallerCheck",
    "CallerCheckDependency",
    "RequestClientDependency",
    "SignedInOwnerDependency",
    "ClientCaller",
    "SessionOwner",
    "ClientRegistryDependency",
    "UNKNOWN_TOKEN_MESSAGE",
    "VIA_HEADER",
    "check_client_token",
    "client_token_refusal",
    "get_caller_check",
    "get_request_client",
    "get_signed_in_owner",
    "get_client_registry",
    "refuse_unset_requirement",
    "require_client_token",
]
