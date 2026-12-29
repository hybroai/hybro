"""Who the owner is, and whether a client needs a token, after an upgrade.

The identity that a new owner account takes decides who owns the stored rooms
and sessions. These tests start over the database of each kind of install: a
new one, one with an owner account, and one of 0.4.x with data and no account.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

import container
from account.models import UserRecord
from account.passwords import hash_password
from account.protocols import (
    AccountExists,
    OwnerCreate,
    SetupRequest,
    SignInRequest,
)
from tests._core_mongo import MONGO_KINDS, core_mongo
from tests.fakes.account import FAST_SCRYPT

T0 = datetime(2026, 11, 1, tzinfo=UTC)
PASSWORD = "correct horse battery"
OWNER = {"name": "Ada", "email": "ada@example.com", "password": PASSWORD}
# The one identity that every install in the default mode stored its data under.
STORED_ID = "user_local_developer"


@pytest.fixture(params=MONGO_KINDS)
async def mongo(request):
    async with core_mongo(request.param) as mongo:
        yield mongo


async def _start(mongo) -> tuple[Any, Any, Any]:
    """What a backend start does here: the account, the clients, the switch."""
    account = container.create_owner_account(mongo=mongo, params=FAST_SCRYPT)
    clients = container.create_client_registry(mongo=mongo)
    seeded = await container.seed_token_requirement(clients=clients, mongo=mongo)
    return account, clients, seeded


async def _create(account, how: str) -> str:
    """Create the owner in one of the two ways; the identity it took."""
    if how == "command":
        return (await account.create_owner(OwnerCreate(**OWNER))).user_id
    code = (await account.issue_setup_code()).code
    new = await account.setup(
        SetupRequest(code=code, **OWNER), address="10.0.0.1", user_agent="Firefox"
    )
    return new.owner.user_id


async def _stored(mongo, name: str) -> list[dict[str, Any]]:
    return await mongo.collection(name).find({}, projection={"_id": 0})


@pytest.mark.parametrize("how", ["setup link", "command"])
async def test_a_new_install_takes_the_fixed_identity_and_requires_a_token(mongo, how):
    account, clients, seeded = await _start(mongo)

    assert (seeded.required, seeded.started_off) == (True, False)
    assert await _create(account, how) == STORED_ID

    # The account counts as data at the next start, and the switch stays on.
    account, clients, seeded = await _start(mongo)
    assert (seeded.required, seeded.started_off) == (True, False)
    assert await clients.token_required() is True
    assert (await account.acting_owner()).user_id == STORED_ID


@pytest.mark.parametrize("how", ["setup link", "command"])
async def test_an_install_of_0_4_keeps_its_data_and_its_open_client_api(mongo, how):
    room = {"room_id": "room-1", "room_owner_id": STORED_ID, "room_name": "Plans"}
    session = {"session_id": "session-1", "owner_user_id": STORED_ID}
    await mongo.collection("rooms").insert_one(dict(room))
    await mongo.collection("sessions").insert_one(dict(session))

    account, clients, seeded = await _start(mongo)
    assert (seeded.required, seeded.started_off) == (False, True)

    # The new account is the identity that owns the stored records.
    assert await _create(account, how) == STORED_ID
    assert await _stored(mongo, "rooms") == [room]
    assert await _stored(mongo, "sessions") == [session]

    _, clients, seeded = await _start(mongo)
    assert (seeded.required, seeded.started_off) == (False, True)
    assert await clients.token_required() is False


# An account created on 0.5.x in Clerk mode took a listed administrator's id.
@pytest.mark.parametrize("user_id", [STORED_ID, "user_admin"])
@pytest.mark.parametrize("required", [True, False])
async def test_an_install_with_an_account_keeps_the_owner_and_the_switch(
    mongo, user_id, required
):
    record = UserRecord(
        user_id=user_id,
        name="Ada",
        email="ada@example.com",
        password=hash_password(PASSWORD, FAST_SCRYPT),
        password_id="password-1",
        created_at=T0,
        updated_at=T0,
    )
    await mongo.collection("users").insert_one(record.model_dump())
    _, clients, _ = await _start(mongo)
    await clients.set_token_required(required)
    users = await _stored(mongo, "users")

    account, clients, seeded = await _start(mongo)

    assert seeded.required is required
    assert await clients.token_required() is required
    assert (await account.acting_owner()).user_id == user_id
    with pytest.raises(AccountExists):
        await account.create_owner(OwnerCreate(**OWNER))
    signed_in = await account.sign_in(
        SignInRequest(email="ada@example.com", password=PASSWORD),
        address="10.0.0.1",
        user_agent="Firefox",
    )
    assert signed_in.owner.user_id == user_id
    assert await _stored(mongo, "users") == users
