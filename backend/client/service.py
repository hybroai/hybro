"""The clients of an instance and their tokens."""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal

from client.models import (
    BUILT_IN_CLIENT_IDS,
    NO_TOKEN,
    NO_TOKEN_CLIENT_ID,
    TOKEN_PREFIX,
    ClientIdentity,
    ClientList,
    ClientRecord,
    ClientView,
    ClientWithToken,
    TokenRequirement,
    Via,
    token_digest,
)
from client.protocols import (
    ClientBuiltIn,
    ClientManaged,
    ClientNotFound,
    ClientRevoked,
    ClientStore,
    TokenRequirementLocked,
    TokenRequirementUnset,
)
from common.observability import events as E
from common.observability import log_id
from common.utils.logger import get_logger
from common.utils.time import utcnow

logger = get_logger(__name__)

# The bundled orchestrator's own client: created at every start if absent.
MANAGED_CLIENT_ID = "hybro_orchestrator"
MANAGED_CLIENT_NAME = "Hybro Orchestrator Agent"

ManagedClientState = Literal["created", "kept", "restored"]

# Last use is shown to the owner; one write a minute per client is enough.
_TOUCH_INTERVAL = timedelta(minutes=1)


def _new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def _view(record: ClientRecord) -> ClientView:
    return ClientView(
        client_id=record.client_id,
        name=record.name,
        has_token=record.has_token,
        answer_grant=record.answer_grant and record.has_token,
        token_last4=record.token_last4 if record.has_token else None,
        created_at=record.created_at,
        last_used_at=record.last_used_at,
        last_used_via=record.last_used_via,
        revoked_at=record.revoked_at,
        managed=record.managed_by is not None,
    )


def _with_token(record: ClientRecord, token: str) -> ClientWithToken:
    return ClientWithToken(**_view(record).model_dump(), token=token)


class ClientService:
    def __init__(
        self,
        store: ClientStore,
        *,
        auth_mode: Literal["mock", "clerk"],
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self._store = store
        self._auth_mode = auth_mode
        self._now = now

    async def create(self, name: str) -> ClientWithToken:
        token = _new_token()
        now = self._now()
        record = ClientRecord(
            client_id="client_" + secrets.token_hex(12),
            name=name,
            token_hash=token_digest(token),
            token_last4=token[-4:],
            created_at=now,
            updated_at=now,
        )
        await self._store.insert(record)
        return _with_token(record, token)

    async def list_clients(self) -> ClientList:
        return ClientList(clients=[_view(r) for r in await self._store.list_all()])

    async def _refuse_managed(self, client_id: str) -> None:
        """Refuse an owner's change to a client Hybro manages.

        A read before the write is enough: ``managed_by`` is set when the
        record is inserted and never changed, so the record cannot become
        managed between this read and the caller's write.
        """
        record = await self._store.get(client_id)
        if record is None:
            raise ClientNotFound
        if record.managed_by is not None:
            raise ClientManaged

    async def rename(self, client_id: str, name: str) -> ClientView:
        await self._refuse_managed(client_id)
        updated = await self._store.update(
            client_id, {"name": name, "updated_at": self._now()}
        )
        if updated is None:
            raise ClientNotFound
        return _view(updated)

    async def rotate(self, client_id: str) -> ClientWithToken:
        await self._refuse_managed(client_id)
        token = _new_token()
        updated = await self._store.update(
            client_id,
            {
                "token_hash": token_digest(token),
                "token_last4": token[-4:],
                "updated_at": self._now(),
            },
            live_only=True,
        )
        if updated is None:
            if await self._store.get(client_id) is None:
                raise ClientNotFound
            raise ClientRevoked
        return _with_token(updated, token)

    async def revoke(self, client_id: str) -> ClientView:
        await self._refuse_managed(client_id)
        now = self._now()
        updated = await self._store.update(
            client_id,
            {
                "token_hash": None,
                "token_last4": None,
                # In the same write as the revoke, so no revoked client keeps it.
                "answer_grant": False,
                "revoked_at": now,
                "updated_at": now,
            },
            live_only=True,
        )
        if updated is None:
            # Already revoked: report it as it is.
            current = await self._store.get(client_id)
            if current is None:
                raise ClientNotFound
            return _view(current)
        return _view(updated)

    async def set_answer_grant(self, client_id: str, granted: bool) -> ClientView:
        """Let a client answer permission questions, or stop it.

        Never on a built-in client, nor on a client Hybro manages, on or off.
        The write applies only while the client is live, so a grant that races
        a revoke never leaves a revoked holder.
        Rotate and rename keep it: it belongs to the client, not the token.
        """
        if client_id in BUILT_IN_CLIENT_IDS:
            raise ClientBuiltIn
        await self._refuse_managed(client_id)
        updated = await self._store.update(
            client_id,
            {"answer_grant": granted, "updated_at": self._now()},
            live_only=True,
        )
        if updated is None:
            current = await self._store.get(client_id)
            if current is None:
                raise ClientNotFound
            if granted:
                raise ClientRevoked
            # A revoked client holds no grant; clearing it changes nothing.
            return _view(current)
        logger.emit(
            E.CLIENT_ANSWER_GRANT_CHANGED,
            client_id=log_id(client_id),
            granted=granted,
        )
        return _view(updated)

    async def ensure_managed_client(self) -> ManagedClientState:
        """Make sure the bundled orchestrator's client exists, live and granted.

        For the composition root only, never a route, and not on
        ``ClientRegistry``. Inserts the record when absent (``created``); a
        lost insert keeps the stored record. A stored managed record that was
        revoked or lost its grant (only an older checkout on the same
        database can do that) is restored in one write (``restored``);
        otherwise it is ``kept``. A stored client with the id that is not
        managed stops startup: no route can create one, since ids are
        generated.
        """
        now = self._now()
        record = ClientRecord(
            client_id=MANAGED_CLIENT_ID,
            name=MANAGED_CLIENT_NAME,
            managed_by="hybro",
            answer_grant=True,
            created_at=now,
            updated_at=now,
        )
        if await self._store.insert_if_absent(record):
            return "created"
        stored = await self._store.get(MANAGED_CLIENT_ID)
        if stored is None or stored.managed_by is None:
            raise RuntimeError(
                f"The client {MANAGED_CLIENT_ID} exists and is not managed by Hybro."
            )
        if stored.revoked_at is None and stored.answer_grant:
            return "kept"
        restored = await self._store.update(
            MANAGED_CLIENT_ID,
            {
                "revoked_at": None,
                "answer_grant": True,
                "name": MANAGED_CLIENT_NAME,
                "updated_at": now,
            },
        )
        if restored is None:
            raise RuntimeError(f"The client {MANAGED_CLIENT_ID} could not be restored.")
        return "restored"

    async def issue_managed_token(self, client_id: str) -> str:
        """Give a live managed client a new token and return it.

        For the composition root only, never a route. The new digest replaces
        the old one in one write, so the previous token stops at once. The raw
        token is returned to the caller, never stored, logged or written to a
        file. Any other client, and a revoked one, is ``ClientNotFound``.
        """
        record = await self._store.get(client_id)
        if record is None or record.managed_by is None:
            raise ClientNotFound
        token = _new_token()
        updated = await self._store.update(
            client_id,
            {
                "token_hash": token_digest(token),
                "token_last4": token[-4:],
                "updated_at": self._now(),
            },
            live_only=True,
        )
        if updated is None:
            raise ClientNotFound
        return token

    async def may_answer_permission_questions(self, client: ClientIdentity) -> bool:
        """Whether this client may answer permission questions now.

        False for a built-in client, an unknown one and a revoked one, whatever
        a record carries; the stored record decides, not the identity passed in.
        """
        if client.client_id in BUILT_IN_CLIENT_IDS or not client.has_token:
            return False
        record = await self._store.get(client.client_id)
        return record is not None and record.has_token and record.answer_grant

    async def resolve(self, token: str, *, via: Via = "api") -> ClientIdentity | None:
        """The client of a current token; ``None`` for any other value.

        Its last use and how it connected (``via``) are recorded for the owner.
        """
        if not token.startswith(TOKEN_PREFIX):
            return None
        token_hash = token_digest(token)
        record = await self._store.get_by_token_hash(token_hash)
        if (
            record is None
            or not record.has_token
            or record.token_hash is None
            or not hmac.compare_digest(record.token_hash, token_hash)
        ):
            return None
        now = self._now()
        if (
            record.last_used_at is None
            or now - record.last_used_at >= _TOUCH_INTERVAL
            or record.last_used_via != via
        ):
            try:
                await self._store.touch(record.client_id, now, via)
            except Exception as exc:
                # The time is only shown to the owner; the request goes on.
                logger.emit(
                    E.CLIENT_LAST_USE_WRITE_FAILED, exc=exc, client_id=record.client_id
                )
        return record.identity()

    async def is_current(self, client_id: str, token_hash: str) -> bool:
        """Whether this client still has a token with this digest.

        A read only: it records no use. A rotation or a revoke changes the
        stored digest, so it turns false.
        """
        if client_id in BUILT_IN_CLIENT_IDS:
            return False
        record = await self._store.get(client_id)
        return (
            record is not None
            and record.has_token
            and record.token_hash is not None
            and hmac.compare_digest(record.token_hash, token_hash)
        )

    async def identities(self, client_ids: list[str]) -> dict[str, ClientIdentity]:
        wanted = list(dict.fromkeys(client_ids))
        found = {
            record.client_id: record.identity()
            for record in await self._store.list_by_ids(
                [i for i in wanted if i != NO_TOKEN_CLIENT_ID]
            )
        }
        if NO_TOKEN_CLIENT_ID in wanted:
            found[NO_TOKEN_CLIENT_ID] = NO_TOKEN
        return found

    async def token_required(self) -> bool:
        """Whether a Client API request needs a token: the owner's switch.

        A switch that was never created requires one, so a failed startup
        never leaves the Client API open. The deprecated Clerk mode always
        requires one, whatever was stored before it was set.
        """
        if self._auth_mode == "clerk":
            return True
        requirement = await self._store.get_requirement()
        return requirement is None or requirement.required

    async def token_requirement(self) -> TokenRequirement:
        requirement = await self._store.get_requirement()
        if requirement is None:
            raise TokenRequirementUnset
        if self._auth_mode == "clerk":
            return requirement.model_copy(update={"required": True})
        return requirement

    async def set_token_required(self, required: bool) -> TokenRequirement:
        if self._auth_mode == "clerk" and not required:
            raise TokenRequirementLocked
        updated = await self._store.set_requirement(required, self._now())
        if updated is None:
            raise TokenRequirementUnset
        return updated

    async def seed_token_requirement(
        self, *, existing_install: bool
    ) -> TokenRequirement:
        """Create the switch once, at backend startup, before any request.

        It starts on for an install with no data yet, and off for one that
        already has some, so its connected clients keep working. It always
        starts on in Clerk mode, which required a credential before. A switch
        that exists is returned unchanged.
        """
        required = self._auth_mode == "clerk" or not existing_install
        return await self._store.seed_requirement(
            TokenRequirement(
                required=required, started_off=not required, updated_at=self._now()
            )
        )


__all__ = ["ClientService"]
