"""The real approval service over in-memory stores, with no Run behind it.

Everything from the request to the room log is the production code: the HITL
service, its coordinator and reconciler, both approval repositories over an
in-memory Mongo collection, and the event publisher. ``lose`` names event
types whose next log write fails; the publisher then reports ``FAILED`` and
raises nothing, as the real one does.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from approval.adapters import HITLDeliveryAdapter
from approval.application import HITLApplicationCoordinator
from approval.factory import create_hitl_service
from approval.reconciler import HITLLifecycleReconciler
from approval.repository import HITLLifecycleStore, HITLRequestStore
from common.dto import DeliveryEmitStatus
from delivery.config import DeliveryConfig
from delivery.sse.deduplication import TerminalStatusDeduplicator
from execution.orchestrator.public_text import sanitize_public_text
from tests._in_memory_mongo import collection
from tests.fakes.room_events import InMemoryRoomEventStore
from tests.test_delivery_event_publisher import make_publisher

ROOM = "room-1"


class LossyPublisher:
    """The real publisher; each ``lose`` entry makes one write fail."""

    def __init__(self, room_events: InMemoryRoomEventStore) -> None:
        self._publisher = make_publisher(
            room_events=room_events,
            dedup=TerminalStatusDeduplicator(config=DeliveryConfig()),
            single_instance=True,
        )
        self.lose: list[str] = []

    async def emit_checked(self, event) -> DeliveryEmitStatus:
        if event.event_type in self.lose:
            self.lose.remove(event.event_type)
            return DeliveryEmitStatus.FAILED
        return await self._publisher.emit_checked(event)

    async def emit(self, event) -> bool:
        return await self.emit_checked(event) == DeliveryEmitStatus.DELIVERED


class _Persistence:
    """The container's HITL persistence: the request store and message reads."""

    def __init__(self, requests: HITLRequestStore) -> None:
        self._requests = requests

    def __getattr__(self, name: str):
        return getattr(self._requests, name)

    async def get_room_user_message_by_message_id(self, _message_id):
        return None

    async def resolve_client_request_id_for_message_id(self, _message_id):
        return None


class _RoomFiles:
    @asynccontextmanager
    async def write_lease(self, *_args, **_kwargs):
        yield


async def approval_world(
    *,
    room_events: InMemoryRoomEventStore | None = None,
    secrets: tuple[str, ...] = (),
    approval_deadline_hours: float | None = None,
) -> SimpleNamespace:
    events = room_events or InMemoryRoomEventStore()
    publisher = LossyPublisher(events)
    rows = collection("hitl_requests")
    interactions = collection("hitl_interactions")
    commands = collection("hitl_resume_commands")
    lifecycle = HITLLifecycleStore(
        interactions=interactions,
        resume_commands=commands,
        hitl_requests=rows,
    )
    requests = HITLRequestStore(hitl_requests=rows, message_writer=None)
    await lifecycle.ensure_indexes()
    await requests.ensure_indexes()
    application = HITLApplicationCoordinator(lifecycle=lifecycle)

    async def project_run_answer(*, hitl_result, response):
        """The container's projector does nothing for a Step's question."""
        del hitl_result, response

    application.bind_run_answer_projector(project_run_answer)
    service = create_hitl_service(
        persistence=_Persistence(requests),
        delivery=HITLDeliveryAdapter(publisher),
        lifecycle=lifecycle,
        application=application,
        room_files=_RoomFiles(),
        public_secret_values=secrets,
        approval_deadline_hours=approval_deadline_hours,
        public_text_sanitizer=sanitize_public_text,
    )
    reconciler = HITLLifecycleReconciler(
        lifecycle=lifecycle, service=service, application=application
    )

    async def log(kind: str | None = None) -> list[dict[str, Any]]:
        records = await events.read_range(
            ROOM, after=-1, limit=10_000, include_skipped=False
        )
        return [r["payload_public"] for r in records if kind in (None, r["kind"])]

    async def interaction(interaction_id: str) -> dict[str, Any] | None:
        return await lifecycle.get_interaction_strict(interaction_id)

    async def interaction_of(message_id: str) -> dict[str, Any] | None:
        return await interactions.find_one({"user_message_id": message_id})

    async def expire_leases() -> None:
        """The process that was applying an answer died long ago."""
        await interactions.update_one(
            {"status": "applying"},
            {
                "$set": {
                    "application_lease_expires_at": datetime(2020, 1, 1, tzinfo=UTC)
                }
            },
        )

    async def row(interaction_id: str) -> dict[str, Any]:
        found = await rows.find_one({"interaction_id": interaction_id})
        assert found is not None
        return found

    async def respond(interaction_id: str, text: str) -> dict[str, Any]:
        request_id = (await row(interaction_id))["request_id"]
        return await service.handle_batch_response(
            conversation_id=ROOM,
            interaction_id=interaction_id,
            answers=[{"request_id": request_id, "user_input": text}],
            user_id="owner-1",
        )

    return SimpleNamespace(
        service=service,
        application=application,
        lifecycle=lifecycle,
        requests=requests,
        rows=rows,
        interactions=interactions,
        commands=commands,
        reconciler=reconciler,
        publisher=publisher,
        events=events,
        log=log,
        interaction=interaction,
        interaction_of=interaction_of,
        expire_leases=expire_leases,
        row=row,
        respond=respond,
    )
