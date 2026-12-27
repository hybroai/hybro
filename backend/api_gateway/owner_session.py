"""The owner's sign-in, and the dependencies that resolve it.

A sign-in has two halves, and a request needs both: the ``hybro_session``
cookie, which the browser sends to every port of the host, and the browser
token, which Hybro's page keeps in its origin's storage and sends as
``X-Hybro-Browser-Token``.

``get_current_user`` is the user dependency of every owner route. Nothing else
counts there: a bearer header, a Clerk token or a ``?token=`` query opens
nothing. Before the account exists no sign-in resolves, so every owner route
refuses.
"""

from __future__ import annotations

from typing import Annotated, NoReturn

from fastapi import Depends, HTTPException, Request, Response
from pydantic import Field

from account.protocols import (
    AccountExists,
    BrowserNotFound,
    InvalidCredentials,
    InvalidSetupCode,
    NewSession,
    NoAccount,
    OwnerAccount,
    OwnerIdRequired,
    OwnerProfile,
    SignedIn,
    TooManyAttempts,
)
from common.auth import ClerkUser

SESSION_COOKIE = "hybro_session"
# The browser keeps the cookie as long as an unused session stays valid.
SESSION_COOKIE_MAX_AGE = 30 * 24 * 3600
# Read from the request and not declared in the schema. The name ends in
# "token", so the log redaction hides its value.
BROWSER_TOKEN_HEADER = "X-Hybro-Browser-Token"


class SignedInOwner(OwnerProfile):
    """The answer to sign-in and setup, the only place that holds the token."""

    browser_token: str = Field(repr=False)


def get_owner_account(request: Request) -> OwnerAccount:
    account: OwnerAccount | None = getattr(request.app.state, "owner_account", None)
    if account is None:
        raise HTTPException(
            503,
            detail={
                "code": "account_unavailable",
                "message": "The owner account is unavailable.",
            },
        )
    return account


OwnerAccountDependency = Annotated[OwnerAccount, Depends(get_owner_account)]


async def get_optional_owner_session(
    request: Request, account: OwnerAccountDependency
) -> SignedIn | None:
    cookie = request.cookies.get(SESSION_COOKIE)
    browser_token = request.headers.get(BROWSER_TOKEN_HEADER)
    if not cookie or not browser_token:
        return None
    return await account.resolve(f"{cookie}.{browser_token}")


async def get_owner_session(
    session: Annotated[SignedIn | None, Depends(get_optional_owner_session)],
) -> SignedIn:
    """The signed-in owner; a bearer header does not count."""
    if session is None:
        raise HTTPException(
            401,
            detail={"code": "not_signed_in", "message": "Sign in to continue."},
        )
    return session


OptionalOwnerSessionDependency = Annotated[
    SignedIn | None, Depends(get_optional_owner_session)
]
OwnerSessionDependency = Annotated[SignedIn, Depends(get_owner_session)]


def _user(session: SignedIn) -> ClerkUser:
    owner: OwnerProfile = session.owner
    return ClerkUser(
        user_id=owner.user_id,
        session_id=session.session_id,
        claims={"email": owner.email, "name": owner.name},
    )


async def get_current_user(session: OwnerSessionDependency) -> ClerkUser:
    """The signed-in owner; 401 ``not_signed_in`` for anyone else."""
    return _user(session)


async def get_optional_user(
    session: OptionalOwnerSessionDependency,
) -> ClerkUser | None:
    """The signed-in owner, or ``None`` for a request without a valid sign-in."""
    return _user(session) if session is not None else None


def signed_in(request: Request, response: Response, new: NewSession) -> SignedInOwner:
    """Give the browser its two halves: the cookie, and the token in the body.

    The cookie is host-only, so it is sent to every port of this host and
    nowhere else. The body must not be stored.
    """
    cookie, browser_token = new.token.split(".")
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        SESSION_COOKIE,
        cookie,
        max_age=SESSION_COOKIE_MAX_AGE,
        path="/",
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )
    return SignedInOwner(**new.owner.model_dump(), browser_token=browser_token)


def clear_session_cookie(request: Request, response: Response) -> None:
    response.delete_cookie(
        SESSION_COOKIE,
        path="/",
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
    )


def _refuse(status: int, code: str, message: str, **extra: object) -> NoReturn:
    raise HTTPException(status, detail={"code": code, "message": message, **extra})


def refuse_account_error(exc: Exception) -> NoReturn:
    """The HTTP answer for a refusal of the account module."""
    if isinstance(exc, AccountExists):
        _refuse(409, "account_exists", "The owner account already exists.")
    if isinstance(exc, NoAccount):
        _refuse(409, "no_account", "No owner account exists yet.")
    if isinstance(exc, InvalidSetupCode):
        _refuse(
            403,
            "invalid_setup_code",
            "This setup link is no longer valid. It may have expired or been replaced. "
            "On the machine that runs Hybro, run `hybro status` and open the new link.",
        )
    if isinstance(exc, InvalidCredentials):
        _refuse(401, "invalid_credentials", "The email or the password is wrong.")
    if isinstance(exc, OwnerIdRequired):
        _refuse(
            409,
            "owner_id_required",
            "Choose which administrator the owner account takes over.",
            choices=list(exc.choices),
        )
    if isinstance(exc, TooManyAttempts):
        _refuse(
            429, "too_many_attempts", "Too many attempts at once. Try again shortly."
        )
    if isinstance(exc, BrowserNotFound):
        _refuse(404, "browser_not_found", "No signed-in browser has this id.")
    raise exc


ACCOUNT_ERRORS = (
    AccountExists,
    NoAccount,
    InvalidSetupCode,
    InvalidCredentials,
    OwnerIdRequired,
    TooManyAttempts,
    BrowserNotFound,
)
