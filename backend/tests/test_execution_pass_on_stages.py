"""The stage of a pass on the Run recorded and the log may not show yet.

``get_pass_on_stages`` reads the Step's own Run by id, whatever its status,
and gives ``passing_on`` while the kernel will still publish the pass on,
``canceled`` when it never will, and no stage once the question reached
publication (the log then has its own records).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from common.dto.hitl import PassOnStage
from execution.facade import ExecutionFacade
from execution.orchestrator.models import ToolBatchEntry, ToolResult
from execution.orchestrator.run_state import SURFACE_AGENT_QUESTIONS_TOOL_NAME
from execution.orchestrator_routing import DualRuntimeRouter
from tests.test_orchestrator_client_question_action import (
    INTERACTION_ID,
    REVISION,
    held_run,
)

Q = INTERACTION_ID
ROUND_0 = f"pass_on:{Q}:{REVISION}"


def _run(
    *,
    status: str = "waiting_external",
    processed: tuple[str, ...] = (ROUND_0,),
    surfaces: tuple[ToolBatchEntry, ...] = (),
    conversation_id: str | None = None,
    **entry,
):
    run = held_run(status=status, processed=list(processed))
    batches = list(run.tool_batches)
    held = batches[0].entries[0].model_copy(update=entry)
    batches[0] = batches[0].model_copy(update={"entries": [held]})
    if surfaces:
        batches[1] = batches[1].model_copy(
            update={"entries": [*batches[1].entries, *surfaces]}
        )
    update: dict[str, object] = {"tool_batches": batches}
    if conversation_id is not None:
        update["conversation_id"] = conversation_id
    return run.model_copy(update=update)


def _surface(
    call_id: str,
    *,
    state: str = "terminal",
    refused: bool = False,
    public: bool = False,
    interaction_id: str = Q,
) -> ToolBatchEntry:
    result = None
    if state == "terminal":
        result = ToolResult(
            call_id=call_id,
            tool_name=SURFACE_AGENT_QUESTIONS_TOOL_NAME,
            status="failed" if refused else "completed",
            content=[],
            artifact_refs=[],
            error_code="surface_publication_failed" if refused else None,
        )
    return ToolBatchEntry(
        call_id=call_id,
        assistant_message_id="assistant-surface",
        source_index=0,
        tool_name=SURFACE_AGENT_QUESTIONS_TOOL_NAME,
        state=state,
        interaction_id=interaction_id,
        surface_for_call_record_id="call-rec-1",
        opaque_public_call_id=f"public-{call_id}" if public else None,
        buffered_terminal_result=result,
    )


class Store:
    def __init__(self, run=None, error: Exception | None = None) -> None:
        self.run = run
        self.error = error
        self.loads: list[str] = []

    async def load(self, run_id):
        self.loads.append(run_id)
        if self.error is not None:
            raise self.error
        if self.run is None or self.run.run_id != run_id:
            return None
        return self.run


class Published:
    def __init__(self, *published: str) -> None:
        self.published = set(published)

    async def is_published(self, interaction_id):
        return interaction_id in self.published


def _router(run, *published: str, error: Exception | None = None):
    store = Store(run, error)
    runtime = SimpleNamespace(run_store=store, hitl_port=Published(*published))
    return DualRuntimeRouter(runtime=runtime), store


async def _stages(run, *published: str, questions=((Q, REVISION),)):
    router, _store = _router(run, *published)
    return await router.get_pass_on_stages("room-1", run.run_id, list(questions))


def _stage(stage: str, round_: int = 0, question: str = Q) -> PassOnStage:
    return PassOnStage(interaction_id=question, round=round_, stage=stage)


@pytest.mark.asyncio
async def test_a_live_run_on_the_question_is_passing_on():
    assert await _stages(_run()) == [_stage("passing_on")]


@pytest.mark.asyncio
async def test_no_pass_on_id_is_no_stage():
    assert await _stages(_run(processed=())) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["canceling", "canceled", "completed", "failed"])
async def test_an_unpublished_pass_on_of_a_canceling_or_ended_run_is_canceled(status):
    assert await _stages(_run(status=status)) == [_stage("canceled")]


@pytest.mark.asyncio
async def test_a_refused_newest_surface_entry_is_canceled():
    run = _run(surfaces=(_surface("s-1", refused=True),))

    assert await _stages(run) == [_stage("canceled")]


@pytest.mark.asyncio
async def test_an_older_round_s_refusal_does_not_cancel_a_later_round():
    run = _run(
        processed=(ROUND_0, f"{ROUND_0}:1"),
        client_question_round=1,
        surfaces=(
            _surface("s-1", refused=True),
            _surface("s-2", state="pending"),
        ),
    )

    assert await _stages(run) == [_stage("passing_on", 1)]


@pytest.mark.asyncio
async def test_an_entry_that_moved_to_another_question_is_canceled():
    run = _run(interaction_id="inter-2", held_interaction_id="inter-2")

    assert await _stages(run) == [_stage("canceled")]


@pytest.mark.asyncio
async def test_an_entry_that_moved_to_a_later_round_is_canceled():
    run = _run(client_question_round=1)

    assert await _stages(run) == [_stage("canceled")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "observation_id",
    [f"pass_on:{Q}0:{REVISION}", f"pass_on:{Q}:{REVISION + 1}", f"{ROUND_0}:01"],
    ids=["prefix-of-another-question", "another-revision", "not-a-round"],
)
async def test_an_id_of_another_question_is_ignored(observation_id):
    assert await _stages(_run(processed=(observation_id,))) == []


@pytest.mark.asyncio
async def test_the_newest_round_with_a_pass_on_id_counts():
    run = _run(processed=(ROUND_0, f"{ROUND_0}:2"), client_question_round=2)

    assert await _stages(run) == [_stage("passing_on", 2)]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["canceling", "completed"])
async def test_a_published_question_reads_passing_on_while_its_entry_is_on_it(
    status,
):
    """The flag is set before the publication's events: the next read has
    them. A canceling Run whose flag is set is not canceled here."""
    assert await _stages(_run(status=status), Q) == [_stage("passing_on")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["waiting_external", "canceling"])
async def test_a_published_question_whose_entry_moved_off_has_no_stage(status):
    run = _run(status=status, interaction_id="inter-2", held_interaction_id=None)

    assert await _stages(run, Q) == []


@pytest.mark.asyncio
async def test_a_surface_entry_with_a_public_call_id_reached_publication():
    run = _run(
        status="canceled",
        interaction_id="inter-2",
        held_interaction_id=None,
        surfaces=(_surface("s-1", public=True),),
    )

    assert await _stages(run) == []


@pytest.mark.asyncio
async def test_a_pending_surface_entry_is_passing_on():
    run = _run(
        interaction_id="inter-2",
        held_interaction_id=None,
        surfaces=(_surface("s-1", state="pending"),),
    )

    assert await _stages(run) == [_stage("passing_on")]


@pytest.mark.asyncio
async def test_an_entry_waiting_on_a_sign_in_is_passing_on():
    assert await _stages(_run(state="auth_required")) == [_stage("passing_on")]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["running", "finalizing", "waiting_external"])
async def test_a_call_that_ended_before_publication_is_canceled(status):
    """A ToolResult ends the call entry but leaves its interaction id and
    round: the kernel never publishes the pass on."""
    run = _run(status=status, state="terminal")

    assert await _stages(run) == [_stage("canceled")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", ["running", "waiting_external", "completed", "failed", "canceled"]
)
async def test_an_ended_call_whose_question_reached_publication_has_no_stage(
    status,
):
    run = _run(status=status, state="terminal")

    assert await _stages(run, Q) == []


@pytest.mark.asyncio
async def test_an_ended_call_with_a_pending_surface_entry_is_passing_on():
    run = _run(state="terminal", surfaces=(_surface("s-1", state="pending"),))

    assert await _stages(run) == [_stage("passing_on")]


@pytest.mark.asyncio
async def test_each_question_gets_its_own_stage():
    run = _run()

    stages = await _stages(run, questions=((Q, REVISION), ("inter-9", 1)))

    assert stages == [_stage("passing_on")]


@pytest.mark.asyncio
async def test_a_run_of_another_room_or_a_missing_run_raises():
    # The log named this Run for the question, so not finding it is a failed
    # read: the caller marks the read partial instead of trusting the log.
    with pytest.raises(LookupError):
        await _stages(_run(conversation_id="room-2"))

    router, store = _router(None)
    with pytest.raises(LookupError):
        await router.get_pass_on_stages("room-1", "run-x", [(Q, REVISION)])
    assert store.loads == ["run-x"]


@pytest.mark.asyncio
async def test_a_failed_run_load_raises():
    router, _store = _router(None, error=RuntimeError("store down"))

    with pytest.raises(RuntimeError):
        await router.get_pass_on_stages("room-1", "run-x", [(Q, REVISION)])


@pytest.mark.asyncio
async def test_no_questions_read_nothing():
    router, store = _router(_run())

    assert await router.get_pass_on_stages("room-1", "run-1", []) == []
    assert store.loads == []


@pytest.mark.asyncio
async def test_the_execution_facade_delegates_to_the_router():
    run = _run()
    router, _store = _router(run)
    facade = ExecutionFacade(
        room_center=SimpleNamespace(),
        hitl_manager=SimpleNamespace(),
        hitl_message_cancellation=SimpleNamespace(),
        event_publisher=SimpleNamespace(),
        client_request_id_resolver=SimpleNamespace(),
        orchestrator_router=router,
    )

    assert await facade.get_pass_on_stages("room-1", run.run_id, [(Q, REVISION)]) == [
        _stage("passing_on")
    ]
    without = ExecutionFacade(
        room_center=SimpleNamespace(),
        hitl_manager=SimpleNamespace(),
        hitl_message_cancellation=SimpleNamespace(),
        event_publisher=SimpleNamespace(),
        client_request_id_resolver=SimpleNamespace(),
        orchestrator_router=None,
    )
    assert await without.get_pass_on_stages("room-1", run.run_id, [(Q, 1)]) == []
