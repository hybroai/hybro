"""``ExecutionEngine.step_results``: what a step's Run returned and why it
failed, read from the stored Run.

The Runs here are made by the real kernel over the passthrough harness; the
facade reads them through the Run store's ``load_step_results``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from common.dto import StepResult, StepResultError
from common.observability import events as E
from execution.adapters.resources import RoomFilesResourceMaterializer
from execution.facade import ExecutionFacade
from execution.orchestrator.a2a_runtime.resources import freeze_call_manifest
from execution.orchestrator.models import (
    OrchestratorRunState,
    StoredStepResult,
    ToolResult,
)
from execution.orchestrator_routing import step_result_from_stored
from room_files import RoomFiles
from tests._orchestrator_a2a_helpers import binding
from tests._orchestrator_helpers import NeverCancelled, make_run
from tests.fakes.room_files import MemoryFileContentStore
from tests.orchestrator_harness.in_memory import InMemoryOrchestratorRunStore
from tests.test_orchestrator_passthrough import (
    AGENT,
    PDF_ID,
    AgentRuntime,
    answer,
    attachment_manifest,
    file_tool,
    make_passthrough_kernel,
    make_passthrough_run,
    strict_agent_tool,
)
from tests.test_room_files import InMemoryCollection

ROOM = "room-1"
HYBRO_MESSAGE = "Hybro could not complete the call to the agent."
FILE_NOT_ACCEPTED = "The agent does not accept one of the step's files."
SKILL_NOT_FOUND = "The agent has no skill with this id."
QUESTION_REPEATED = (
    "The agent asked again a question it had already asked in this step, so "
    "the step cannot go on. Start a new step."
)
FILE_A = "f" * 32
FILE_B = "e" * 32


def _facade(store) -> ExecutionFacade:
    facade = ExecutionFacade(
        room_center=Mock(),
        hitl_manager=Mock(),
        hitl_message_cancellation=Mock(),
        event_publisher=Mock(),
        client_request_id_resolver=Mock(),
    )
    facade.bind_run_store(store)
    return facade


async def _run(
    outcome: ToolResult | None = None,
    *,
    run_id: str,
    runtime: AgentRuntime | None = None,
    **kernel_args,
) -> OrchestratorRunState:
    (
        kernel,
        store,
        agent,
        history,
        kernel_run_id,
    ) = await make_passthrough_kernel(runtime=runtime, **kernel_args)
    if outcome is not None:
        agent.answers[AGENT] = [outcome]
    result = await kernel.run(
        kernel_run_id, signal=NeverCancelled(), lifecycle=history.lifecycle
    )
    return result.run.model_copy(update={"run_id": run_id})


def _store(*runs: OrchestratorRunState) -> InMemoryOrchestratorRunStore:
    store = InMemoryOrchestratorRunStore()
    for run in runs:
        store.runs[run.run_id] = run
    return store


def _agent_failure(status: str = "failed", **fields) -> ToolResult:
    return answer("", status=status).model_copy(
        update={"error_code": None, "error_message": None, **fields}
    )


async def _read(*runs: OrchestratorRunState, run_ids=None) -> dict[str, StepResult]:
    ids = run_ids if run_ids is not None else [run.run_id for run in runs]
    return await _facade(_store(*runs)).step_results(ROOM, ids)


# -- Returned files ------------------------------------------------------------


async def test_a_completed_run_gives_its_owned_file_ids_in_order():
    returned = answer("Here.").model_copy(
        update={
            "artifact_refs": [
                f"/api/v1/files/{FILE_B}/content",
                "inline-data-artifact-1",
                f"/api/v1/files/{FILE_A}/content",
                f"/api/v1/files/{FILE_B}/content",
            ]
        }
    )
    run = await _run(returned, run_id="run-1")
    assert run.status == "completed"

    results = await _read(run)

    assert results == {
        "run-1": StepResult(run_id="run-1", file_ids=[FILE_B, FILE_A], error=None)
    }


# -- The agent's error, kept apart from Hybro's ---------------------------------


async def test_an_agents_failure_gives_agent_failed_and_the_agents_fields():
    run = await _run(
        _agent_failure(agent_error_code="quota", agent_error_message="No quota."),
        run_id="run-1",
    )

    [result] = (await _read(run)).values()

    assert result.error == StepResultError(
        code="agent_failed",
        message=None,
        agent_code="quota",
        agent_message="No quota.",
    )


async def test_a_failure_without_any_code_has_no_message_even_if_one_is_stored():
    run = await _run(_agent_failure(error_message="exception text"), run_id="run-1")

    [result] = (await _read(run)).values()

    assert result.error == StepResultError(code="agent_failed")


@pytest.mark.parametrize("status", ["rejected", "expired", "canceled"])
async def test_every_unsuccessful_result_status_reads_its_error(status):
    run = await _run(_agent_failure(status), run_id="run-1")
    assert run.terminal_reason == f"agent_{status}"

    [result] = (await _read(run)).values()

    assert result.error == StepResultError(code=f"agent_{status}")


async def test_an_agent_that_cancels_its_task_reads_agent_canceled():
    run = await _run(_agent_failure("canceled"), run_id="run-1")

    [result] = (await _read(run)).values()

    assert result.error is not None
    assert result.error.code == "agent_canceled"
    assert (result.error.agent_code, result.error.agent_message) == (None, None)


async def test_an_agent_sending_file_not_accepted_reads_as_the_agents_code():
    run = await _run(
        _agent_failure(agent_error_code="file_not_accepted", agent_error_message="No."),
        run_id="run-1",
    )

    [result] = (await _read(run)).values()

    assert result.error == StepResultError(
        code="agent_failed", agent_code="file_not_accepted", agent_message="No."
    )


async def test_hybros_file_not_accepted_reads_in_code_with_no_agent_code():
    run = await _run(
        run_id="run-1",
        run=make_passthrough_run(
            resource_manifest=attachment_manifest((PDF_ID, "application/pdf"))
        ),
        tools=[file_tool()],
    )
    assert run.terminal_reason == "passthrough_file_not_accepted"

    [result] = (await _read(run)).values()

    assert result.error == StepResultError(
        code="file_not_accepted", message=FILE_NOT_ACCEPTED
    )
    assert result.file_ids == []


async def test_hybros_skill_not_found_reads_in_code_with_no_agent_code():
    run = await _run(run_id="run-1", run=make_passthrough_run(skill_id="cars"))
    assert run.terminal_reason == "passthrough_skill_not_found"

    [result] = (await _read(run)).values()

    assert result.error == StepResultError(
        code="skill_not_found", message=SKILL_NOT_FOUND
    )
    assert result.file_ids == []


async def test_an_agent_sending_skill_not_found_reads_as_the_agents_code():
    run = await _run(
        _agent_failure(agent_error_code="skill_not_found", agent_error_message="No."),
        run_id="run-1",
    )

    [result] = (await _read(run)).values()

    assert result.error == StepResultError(
        code="agent_failed", agent_code="skill_not_found", agent_message="No."
    )


async def test_a_refusal_before_acceptance_gives_its_code_and_the_fixed_message():
    run = await _run(run_id="run-1", tools=[strict_agent_tool()])
    assert run.terminal_reason == "passthrough_call_rejected"
    stored = run.tool_batches[0].entries[0].buffered_terminal_result
    assert stored.error_message  # Hybro's text, never read

    [result] = (await _read(run)).values()

    assert result.error == StepResultError(
        code=stored.error_code, message=HYBRO_MESSAGE
    )


class MaterializingRuntime(AgentRuntime):
    """Reads the call's files through the real materializer before answering."""

    def __init__(self, room_files: RoomFiles, manifest) -> None:
        super().__init__()
        self.room_files = room_files
        self.manifest = manifest

    async def execute(self, invocation, acceptance, *, signal):
        agent = binding().model_copy(
            update={
                "input_modes": ["application/pdf"],
                "compatible_resource_refs": [PDF_ID],
            }
        )
        frozen = freeze_call_manifest(
            arguments=invocation.arguments,
            run_manifest=self.manifest,
            binding=agent,
            source_conversation_id=ROOM,
            source_room_epoch=1,
        )
        await RoomFilesResourceMaterializer(
            room_files=self.room_files, artifact_writer=AsyncMock()
        ).materialize(
            frozen,
            conversation_id=ROOM,
            room_epoch=1,
            allowed_input_modes=["application/pdf"],
            deadline_at=datetime.now(UTC) + timedelta(minutes=1),
        )
        return await super().execute(invocation, acceptance, signal=signal)


async def test_a_pointed_file_removed_before_dispatch_gives_the_fixed_message():
    # The file was never stored (or was removed): the materializer refuses it.
    room_files = RoomFiles(
        metadata=InMemoryCollection(),
        content=MemoryFileContentStore(),
    )
    manifest = attachment_manifest((PDF_ID, "application/pdf"))
    runtime = MaterializingRuntime(room_files, manifest)
    runtime.answers[AGENT] = [answer("never")]
    run = await _run(
        run_id="run-1",
        runtime=runtime,
        run=make_passthrough_run(resource_manifest=manifest),
        tools=[file_tool(PDF_ID)],
    )
    stored = run.tool_batches[0].entries[0].buffered_terminal_result
    assert stored.error_code == "tool_execution_failed"
    assert "not owned by the room" in stored.error_message

    [result] = (await _read(run)).values()

    assert result.error == StepResultError(
        code="tool_execution_failed", message=HYBRO_MESSAGE
    )


async def test_a_run_stored_before_the_upgrade_reads_the_agents_code_as_code():
    run = await _run(
        _agent_failure(error_code="quota", error_message="the agent's old text"),
        run_id="run-1",
    )

    [result] = (await _read(run)).values()

    assert result.error == StepResultError(code="quota", message=HYBRO_MESSAGE)


async def test_a_budget_exhausted_run_with_a_failed_dispatch_reads_its_error():
    run = await _run(
        _agent_failure(agent_error_code="quota", agent_error_message="No quota."),
        run_id="run-1",
    )
    exhausted = run.model_copy(
        update={"status": "budget_exhausted", "terminal_reason": "deadline"}
    )

    [result] = (await _read(exhausted)).values()

    assert result.error == StepResultError(
        code="agent_failed", agent_code="quota", agent_message="No quota."
    )


async def test_a_budget_exhausted_run_without_a_dispatch_result_reads_no_error():
    run = await _run(answer("ok"), run_id="run-1")
    exhausted = run.model_copy(
        update={
            "status": "budget_exhausted",
            "terminal_reason": "deadline",
            "tool_batches": [],
        }
    )

    assert await _read(exhausted) == {
        "run-1": StepResult(run_id="run-1", file_ids=[], error=None)
    }


async def test_a_completed_run_reads_no_error():
    run = await _run(answer("ok"), run_id="run-1")

    [result] = (await _read(run)).values()

    assert result.error is None


# -- Only settled passthrough Runs of the container ----------------------------


async def test_runs_of_another_container_unsettled_or_not_passthrough_are_left_out():
    mine = await _run(answer("ok"), run_id="run-mine")
    other_room = mine.model_copy(
        update={"run_id": "run-other-room", "conversation_id": "room-2"}
    )
    unsettled = mine.model_copy(update={"run_id": "run-running", "status": "running"})
    model_run = make_run(profile_id="fast").model_copy(
        update={"run_id": "run-model", "status": "completed"}
    )
    assert model_run.profile.profile_id != "passthrough"

    results = await _read(
        mine,
        other_room,
        unsettled,
        model_run,
        run_ids=["run-mine", "run-other-room", "run-running", "run-model", "nope"],
    )

    assert list(results) == ["run-mine"]


async def test_no_run_ids_reads_nothing():
    store = _store()
    store.load_step_results = AsyncMock(side_effect=AssertionError("no read"))

    assert await _facade(store).step_results(ROOM, []) == {}


async def test_more_than_500_ids_are_read_in_chunks():
    run = await _run(answer("ok"), run_id="run-0")
    store = _store(run)
    real = store.load_step_results
    sizes: list[int] = []

    async def load(conversation_id, run_ids):
        sizes.append(len(run_ids))
        return await real(conversation_id, run_ids)

    store.load_step_results = load
    ids = ["run-0", *[f"run-{n}" for n in range(1, 1001)], "run-0"]

    results = await _facade(store).step_results(ROOM, ids)

    assert sizes == [500, 500, 1]
    assert list(results) == ["run-0"]


def test_the_parse_failure_event_is_a_warning_with_the_run_id():
    assert E.STEP_RESULT_PARSE_FAILED.level == logging.WARNING
    assert "run_id" in E.STEP_RESULT_PARSE_FAILED.required


# -- A re-asked question (#332) ---------------------------------------------------


def _stored(**fields) -> StoredStepResult:
    return StoredStepResult(run_id="run-1", status="failed", **fields)


def test_a_re_ask_ended_by_the_kernel_reads_its_code_over_the_call_s():
    """Path A: the call is canceled with another code; the Run's reason wins."""
    result = step_result_from_stored(
        _stored(
            terminal_reason="agent_question_repeated",
            result_status="canceled",
            error_code="interaction_abandoned",
        )
    )

    assert result.error == StepResultError(
        code="agent_question_repeated", message=QUESTION_REPEATED
    )


def test_a_re_ask_failing_the_call_reads_the_fixed_message():
    """Path B: the call's own code, with the fixed message, not Hybro's."""
    result = step_result_from_stored(
        _stored(
            terminal_reason="agent_failed",
            result_status="failed",
            error_code="agent_question_repeated",
        )
    )

    assert result.error == StepResultError(
        code="agent_question_repeated", message=QUESTION_REPEATED
    )


def test_an_agent_s_own_code_agent_question_repeated_does_not_map():
    result = step_result_from_stored(
        _stored(
            terminal_reason="agent_failed",
            result_status="failed",
            agent_error_code="agent_question_repeated",
        )
    )

    assert result.error == StepResultError(
        code="agent_failed", agent_code="agent_question_repeated"
    )
