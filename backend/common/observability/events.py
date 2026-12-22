"""The backend log event catalog.

Every backend log line is one of these events, emitted with
``get_logger(__name__).emit(events.X, **fields)``. ``required`` lists the
fields every call site supplies (bound log context counts); ``system`` marks
lifecycle events; their records carry ``_hybro_system``.
"""

from __future__ import annotations

from logging import DEBUG, ERROR, INFO, WARNING

from common.observability.catalog import Catalog

CATALOG = Catalog()
define = CATALOG.define

# Transport

HTTP_REQUEST_COMPLETED = define(
    "http_request_completed",
    INFO,
    required={"request_id", "method", "route", "status", "outcome", "duration_ms"},
)
LLM_CALL_COMPLETED = define(
    "llm_call_completed",
    INFO,
    required={"provider", "model", "operation", "attempt", "outcome", "duration_ms"},
)
A2A_CALL_COMPLETED = define(
    "a2a_call_completed",
    INFO,
    required={"agent", "operation", "attempt", "outcome", "duration_ms"},
)

# a2a_adapter

ARTIFACT_MATERIALIZATION_FAILED = define(
    "artifact_materialization_failed",
    WARNING,
    required={
        "conversation_id",
        "message_id",
        "artifact_ref",
        "part_slot",
        "failure_code",
    },
)
ARTIFACT_MATERIALIZATION_STORE_RETRIED = define(
    "artifact_materialization_store_retried",
    WARNING,
    required={"conversation_id", "message_id", "attempt", "max_attempts"},
)
A2A_DOCKER_HOST_FALLBACK_SELECTED = define(
    "a2a_docker_host_fallback_selected",
    DEBUG,
    required={"original_url", "fallback_url"},
)
AGENT_CARD_HEALTH_PROBE_TIMED_OUT = define(
    "agent_card_health_probe_timed_out",
    WARNING,
    required={"agent_url", "timeout_seconds"},
)
AGENT_CARD_HEALTH_PROBE_FAILED = define(
    "agent_card_health_probe_failed", WARNING, required={"agent_url"}
)
AGENT_CARD_RESOLUTION_FAILED = define(
    "agent_card_resolution_failed", WARNING, required={"agent_url"}
)
TASK_ARTIFACTS_MATERIALIZATION_FAILED = define(
    "task_artifacts_materialization_failed",
    ERROR,
    required={"operation", "call_record_id", "task_id"},
)
REMOTE_TASK_FETCH_FAILED = define(
    "remote_task_fetch_failed", ERROR, required={"task_id"}
)

# agent

BUNDLED_AGENT_URL_TAKEN = define(
    "bundled_agent_url_taken",
    WARNING,
    required={"bundled_name", "agent_id", "holder_source"},
)
BUNDLED_AGENT_REGISTERED = define(
    "bundled_agent_registered",
    INFO,
    required={"bundled_name", "agent_id"},
    system=True,
)
# source is "manual" or "local".
AGENT_REGISTERED = define(
    "agent_registered", INFO, required={"agent_id", "source"}, system=True
)
BUNDLED_AGENT_REGISTRATION_FAILED = define(
    "bundled_agent_registration_failed", WARNING, required={"bundled_name"}
)
AGENT_HEALTH_PROBE_SUCCEEDED = define(
    "agent_health_probe_succeeded", DEBUG, required={"agent_id", "card_parsed"}
)
AGENT_HEALTH_PROBE_FAILED = define(
    "agent_health_probe_failed", WARNING, required={"agent_id", "status_code"}
)
AGENT_HEALTH_CHECK_FAILED = define(
    "agent_health_check_failed", ERROR, required={"agent_id"}
)
AGENT_HEALTH_CHECK_SKIPPED = define(
    "agent_health_check_skipped", DEBUG, required={"agent_id", "reason"}
)
AGENT_CARD_SYNCED = define(
    "agent_card_synced", DEBUG, required={"agent_id", "changed_field_count"}
)
AGENT_CARD_SYNC_FAILED = define(
    "agent_card_sync_failed", WARNING, required={"agent_id"}
)
AGENT_STATUS_UPDATE_FAILED = define(
    "agent_status_update_failed", ERROR, required={"agent_id", "agent_status"}
)
AGENT_DEACTIVATED = define(
    "agent_deactivated", WARNING, required={"agent_id", "trigger"}, system=True
)
AGENT_REACTIVATED = define(
    "agent_reactivated", INFO, required={"agent_id", "trigger"}, system=True
)
AGENT_HEALTH_RETRY_SCHEDULED = define(
    "agent_health_retry_scheduled",
    DEBUG,
    required={"agent_id", "delay_seconds", "consecutive_failure_count"},
)
AGENT_HEALTH_RETRY_CANCELLED = define(
    "agent_health_retry_cancelled", DEBUG, required={"agent_id"}
)
AGENT_HEALTH_RETRY_FAILED = define(
    "agent_health_retry_failed", ERROR, required={"agent_id"}
)
AGENT_HEALTH_CYCLE_STARTED = define(
    "agent_health_cycle_started", INFO, required={"agent_count"}
)
AGENT_HEALTH_CYCLE_FAILED = define("agent_health_cycle_failed", ERROR)
AGENT_LIVENESS_PROBE_FAILED = define(
    "agent_liveness_probe_failed", WARNING, required={"agent_id"}
)
AGENT_REGISTRATION_FAILED = define(
    "agent_registration_failed", ERROR, required={"provider_id"}
)
LOCAL_AGENT_RECORD_TAKEN_OVER = define(
    "local_agent_record_taken_over", INFO, required={"agent_id", "provider_id"}
)
VISIBLE_AGENTS_LIST_FAILED = define(
    "visible_agents_list_failed", ERROR, required={"user_id", "active_only"}
)
AGENT_INSPECTION_REQUEST_REJECTED = define(
    "agent_inspection_request_rejected", WARNING, required={"inspection"}
)
AGENT_INSPECTION_FAILED = define(
    "agent_inspection_failed", ERROR, required={"inspection"}
)
AGENT_DOCUMENT_PARSE_FAILED = define(
    "agent_document_parse_failed", WARNING, required={"document_kind"}
)
AGENT_RUNTIME_STORE_OPERATION_FAILED = define(
    "agent_runtime_store_operation_failed", ERROR, required={"operation"}
)
AGENT_TEXT_SEARCH_FAILED = define(
    "agent_text_search_failed", WARNING, required={"candidate_count"}
)
AGENT_SELECTION_STARTED = define(
    "agent_selection_started", INFO, required={"user_id", "message_char_count"}
)
AGENT_SELECTION_COMPLETED = define(
    "agent_selection_completed",
    INFO,
    required={"user_id", "strategy", "selected_agent_count", "candidate_count"},
)
AGENT_SELECTION_RERANK_FAILED = define(
    "agent_selection_rerank_failed", WARNING, required={"candidate_count"}
)

# api_gateway

AGENT_CARD_INSPECTION_RECEIVED = define(
    "agent_card_inspection_received", INFO, required={"agent_url"}
)
AGENT_CONNECTION_INSPECTION_RECEIVED = define(
    "agent_connection_inspection_received", INFO, required={"agent_url"}
)
GATEWAY_SEND_MESSAGE_RECEIVED = define(
    "gateway_send_message_received",
    INFO,
    required={"conversation_id", "client_request_id", "mode"},
)
GATEWAY_SEND_MESSAGE_COMPLETED = define(
    "gateway_send_message_completed",
    INFO,
    required={"conversation_id", "message_id", "client_request_id", "outcome"},
)
ACTIVE_RUN_LOOKUP_FAILED = define(
    "active_run_lookup_failed", WARNING, required={"conversation_id"}
)
ACTIVE_TURNS_LOOKUP_FAILED = define(
    "active_turns_lookup_failed", WARNING, required={"error_class", "room_count"}
)
HITL_ROUTE_FAILED = define(
    "hitl_route_failed", ERROR, required={"conversation_id", "operation"}
)
AGENT_SUGGESTION_ROUTE_FAILED = define("agent_suggestion_route_failed", ERROR)
SSE_SNAPSHOT_BUILD_FAILED = define(
    "sse_snapshot_build_failed", WARNING, required={"conversation_id"}
)
ROOM_SNAPSHOT_LATE_EVENT_SKIPPED = define(
    "room_snapshot_late_event_skipped",
    INFO,
    required={"conversation_id", "run_id", "room_seq", "event_type", "reason"},
)
ROOM_SNAPSHOT_SETTLEMENT_CLOSED_QUESTION = define(
    "room_snapshot_settlement_closed_question",
    INFO,
    required={"conversation_id", "run_id", "room_seq", "interaction_id"},
)
SSE_STREAM_STARTED = define(
    "sse_stream_started", INFO, required={"conversation_id", "connection_id"}
)
SSE_STREAM_CLOSED = define(
    "sse_stream_closed", INFO, required={"conversation_id", "connection_id"}
)
SSE_STREAM_FAILED = define("sse_stream_failed", ERROR, required={"conversation_id"})
SSE_CONNECTION_FAILED = define(
    "sse_connection_failed", ERROR, required={"conversation_id"}
)
MESSAGE_CANCELLED = define(
    "message_cancelled", INFO, required={"message_id", "user_id"}
)
MESSAGE_CANCELLATION_FAILED = define(
    "message_cancellation_failed", ERROR, required={"message_id"}
)

# approval

HITL_STORE_OPERATION_FAILED = define(
    "hitl_store_operation_failed", ERROR, required={"operation"}
)
PENDING_HITL_REQUEST_CONFLICT_DETECTED = define(
    "pending_hitl_request_conflict_detected",
    ERROR,
    required={
        "lookup",
        "conversation_id",
        "display_message_id",
        "continuation_message_id",
        "display_request_id",
        "continuation_request_id",
    },
)
PENDING_HITL_DUPLICATE_READBACK_FAILED = define(
    "pending_hitl_duplicate_readback_failed",
    ERROR,
    required={
        "conversation_id",
        "hitl_request_id",
        "display_message_id",
        "continuation_message_id",
    },
)
HITL_REQUEST_REJECTED = define(
    "hitl_request_rejected",
    ERROR,
    required={
        "conversation_id",
        "interaction_id",
        "run_id",
        "public_source",
        "reason",
    },
)
HITL_ROUND_LIMIT_REACHED = define(
    "hitl_round_limit_reached",
    WARNING,
    required={
        "conversation_id",
        "interaction_id",
        "run_id",
        "continuation_message_id",
        "round_count",
        "max_round_count",
    },
)
HITL_REQUEST_PERSIST_FAILED = define(
    "hitl_request_persist_failed",
    ERROR,
    required={
        "conversation_id",
        "interaction_id",
        "run_id",
        "hitl_request_id",
        "public_source",
    },
)
REUSED_HITL_REQUEST_REPAIR_FAILED = define(
    "reused_hitl_request_repair_failed",
    ERROR,
    required={"conversation_id", "interaction_id", "run_id", "hitl_request_id"},
)
HITL_DISPLAY_PROJECTION_FAILED = define(
    "hitl_display_projection_failed",
    WARNING,
    required={"conversation_id", "hitl_request_id", "display_message_id"},
)
HITL_RUN_STATE_READ_FAILED = define(
    "hitl_run_state_read_failed", WARNING, required={"run_id"}
)
HITL_ANSWER_APPLICATION_FAILED = define(
    "hitl_answer_application_failed",
    ERROR,
    required={"interaction_id", "conversation_id", "run_id", "client_request_id"},
)
HITL_INPUT_RECEIVED_EMISSION_FAILED = define(
    "hitl_input_received_emission_failed",
    WARNING,
    required={"hitl_request_id", "interaction_id", "conversation_id"},
)
HITL_RECONCILIATION_PASS_FAILED = define(
    "hitl_reconciliation_pass_failed", ERROR, required={"reconciliation_pass"}
)
HITL_MATERIALIZATION_RESUME_DEFERRED = define(
    "hitl_materialization_resume_deferred",
    WARNING,
    required={"interaction_id", "conversation_id", "run_id"},
)
HITL_INTERACTION_EXPIRY_DEFERRED = define(
    "hitl_interaction_expiry_deferred",
    ERROR,
    required={"interaction_id", "conversation_id", "run_id"},
)
HITL_ANSWER_REFS_REPAIR_DEFERRED = define(
    "hitl_answer_refs_repair_deferred",
    WARNING,
    required={"interaction_id", "conversation_id", "run_id"},
)
HITL_APPLICATION_RESUME_DEFERRED = define(
    "hitl_application_resume_deferred",
    WARNING,
    required={"interaction_id", "conversation_id", "run_id"},
)
HITL_RESUME_COMMAND_RECONCILE_DEFERRED = define(
    "hitl_resume_command_reconcile_deferred",
    WARNING,
    required={"command_id", "interaction_id", "run_id"},
)
HITL_TERMINAL_INTERACTION_RECONCILE_DEFERRED = define(
    "hitl_terminal_interaction_reconcile_deferred",
    WARNING,
    required={"interaction_id", "conversation_id", "run_id"},
)
HITL_TERMINAL_REQUEST_RECONCILE_DEFERRED = define(
    "hitl_terminal_request_reconcile_deferred",
    WARNING,
    required={"hitl_request_id", "interaction_id", "conversation_id"},
)
HITL_OPEN_PROJECTION_RECOVERY_DEFERRED = define(
    "hitl_open_projection_recovery_deferred",
    WARNING,
    required={"interaction_id", "conversation_id", "run_id"},
)

# chat

# The bundled orchestrator's client of the Client API cannot reach it. reason
# is "probe_timeout" or "probe_failed" (logged once, by the first-use probe)
# or "deadline" (a call's own deadline passed while it waited or retried).
CHAT_CLIENT_API_UNAVAILABLE = define(
    "chat_client_api_unavailable", ERROR, required={"reason"}
)
# The Client API refused a call that is not retried. route is the route
# template; code passes through log_id, or is None when the body has none.
CHAT_CLIENT_API_REFUSED = define(
    "chat_client_api_refused", WARNING, required={"route", "status", "code"}
)
# A turn's write lost its state_version check: another writer changed it.
CHAT_TURN_WRITE_CONFLICT = define(
    "chat_turn_write_conflict", ERROR, required={"turn_id"}
)
# The bundled orchestrator was built at startup; managed_client is the managed
# client's state (created, kept or restored).
CHAT_ORCHESTRATOR_READY = define(
    "chat_orchestrator_ready", INFO, required={"managed_client"}
)
# A chat send was stored and its turn's task started.
CHAT_TURN_ACCEPTED = define("chat_turn_accepted", INFO, required={"turn_id", "room_id"})
# A chat send's read of the room's active epoch failed; the send is refused.
CHAT_ROOM_EPOCH_LOOKUP_FAILED = define(
    "chat_room_epoch_lookup_failed", WARNING, required={"conversation_id"}
)
# A turn could not start: no run frame exists, so the room shows a failed send.
CHAT_TURN_START_FAILED = define(
    "chat_turn_start_failed", ERROR, required={"turn_id", "error_class"}
)
# A turn settled. reason is a fixed code; a completion gate's refusal logs
# completion_gate_refused, with the gate's decision literal in decision.
CHAT_TURN_ENDED = define("chat_turn_ended", INFO, required={"turn_id", "status"})
# A turn met an exception it does not end for, or a Client API error it ended
# for. error_class is the exception's class name; code (through log_id) the
# core's error code when it sent one; stage a fixed step of the settlement.
CHAT_TURN_FAILED = define(
    "chat_turn_failed", ERROR, required={"turn_id", "error_class"}
)
# Storing a turn's final message failed; outcome is conflict or the class name.
CHAT_FINAL_STORE_FAILED = define(
    "chat_final_store_failed", ERROR, required={"turn_id", "outcome"}
)
# Canceling an ended turn's open Step failed; the next one goes on.
CHAT_STEP_CANCEL_FAILED = define(
    "chat_step_cancel_failed", WARNING, required={"turn_id", "step_id", "error_class"}
)
# A call's Step waits for the answer to its agent's question: the model sees
# it, or a card shows it to the person.
CHAT_STEP_QUESTION_HELD = define(
    "chat_step_question_held", INFO, required={"turn_id", "step_id", "question_id"}
)
# A Step asks for a permission or a sign-in that is longer than a card shows: it
# was canceled and its call failed with ``agent_question_too_long``.
CHAT_STEP_QUESTION_TOO_LONG = define(
    "chat_step_question_too_long", WARNING, required={"turn_id", "step_id"}
)
# The person's answer on a chat card was accepted, refused by the core, or
# the card canceled (B5 plan 4.8).
CHAT_QUESTION_ANSWERED = define(
    "chat_question_answered", INFO, required={"turn_id", "interaction_id"}
)
CHAT_QUESTION_ANSWER_REFUSED = define(
    "chat_question_answer_refused", WARNING, required={"turn_id", "interaction_id"}
)
CHAT_QUESTION_CANCELED = define(
    "chat_question_canceled", INFO, required={"turn_id", "interaction_id"}
)
# A Step with no stream event 60 s after its receipt was read by id.
CHAT_STEP_READ_BY_ID = define(
    "chat_step_read_by_id", INFO, required={"turn_id", "step_id"}
)
# The Session event stream is read again; reason is a fixed code.
CHAT_STREAM_RECONNECT = define(
    "chat_stream_reconnect", INFO, required={"turn_id", "reason"}
)
# The stream's cursor write failed, or its reader ended with an exception.
CHAT_STREAM_READER_FAILED = define(
    "chat_stream_reader_failed", WARNING, required={"turn_id", "stage", "error_class"}
)
# Recovery took an open turn. status is its stored status; trigger is
# done_callback, pass or cancel.
CHAT_TURN_RECOVERED = define(
    "chat_turn_recovered", INFO, required={"turn_id", "status", "trigger"}
)
# A recovery attempt ended with the turn still open; attempt counts this
# process's failed attempts of the turn.
CHAT_TURN_RECOVERY_FAILED = define(
    "chat_turn_recovery_failed", ERROR, required={"turn_id", "error_class", "attempt"}
)
# A turn was ended failed interrupted without a run frame; cause is a fixed
# code (room_gone, cap, invalid or room_deleting).
CHAT_TURN_ENDED_FRAMELESS = define(
    "chat_turn_ended_frameless", ERROR, required={"turn_id", "cause"}
)
# A room's Session closed under a turn before any Step was accepted, and the
# turn opened the next one; session_count is the new Session's number.
CHAT_SESSION_REOPENED = define(
    "chat_session_reopened", INFO, required={"room_id", "session_count"}
)
# A Step send answered file_not_found (a copy is gone): the call's
# attachments were copied into the Session again, once.
CHAT_FILE_RECOPIED = define("chat_file_recopied", INFO, required={"turn_id", "step_id"})
# A Session delete the chat orchestrator sent is not done: error_class names
# a failure with no answer, status and code a refusal.
CHAT_SESSION_DELETE_FAILED = define(
    "chat_session_delete_failed", WARNING, required={"session_id"}
)
# The chat orchestrator's state of a deleted room: its turns, its link and
# its Sessions. done is False when the deletion is to be retried.
CHAT_ROOM_STATE_DELETED = define(
    "chat_room_state_deleted", INFO, required={"room_id", "done"}
)
# A turn's cancel moved on; phase is a fixed code.
CHAT_TURN_CANCEL = define("chat_turn_cancel", INFO, required={"turn_id", "phase"})
# One pass of the chat recovery failed; the next runs at the next interval.
CHAT_RECOVERY_PASS_FAILED = define(
    "chat_recovery_pass_failed", ERROR, required={"error_class"}
)

# common

REMOVED_CONFIG_FIELDS_IGNORED = define(
    "removed_config_fields_ignored", WARNING, required={"removed_fields"}
)
CONFIG_INSTANCES_IGNORED = define("config_instances_ignored", WARNING)
INVALID_ARTIFACT_PART_DROPPED = define(
    "invalid_artifact_part_dropped", WARNING, required={"reason"}
)
A2A_PART_SKIPPED = define("a2a_part_skipped", WARNING, required={"part_kind"})
TASK_MESSAGE_RESOLVED = define("task_message_resolved", DEBUG, required={"source"})
TASK_MESSAGE_NOT_FOUND = define("task_message_not_found", WARNING, required={"task_id"})
TASK_ARTIFACT_ID_NOT_FOUND = define("task_artifact_id_not_found", WARNING)
TASK_ARTIFACT_MERGED = define(
    "task_artifact_merged", DEBUG, required={"artifact_id", "merge_action"}
)
TASK_ARTIFACT_APPEND_TARGET_NOT_FOUND = define(
    "task_artifact_append_target_not_found", WARNING, required={"artifact_id"}
)
INDEX_CREATION_FAILED = define(
    "index_creation_failed",
    WARNING,
    required={"collection_name", "index_name", "critical"},
)
INDEX_CONFLICT_DETECTED = define(
    "index_conflict_detected",
    WARNING,
    required={"collection_name", "index_name", "critical"},
)
INDEX_RECREATION_FAILED = define(
    "index_recreation_failed",
    ERROR,
    required={"collection_name", "index_name", "critical"},
)
SEARCH_INDEX_CREATION_FAILED = define(
    "search_index_creation_failed", WARNING, required={"index_name"}
)

# container

MULTI_WORKER_SAFETY_CHECK_PASSED = define("multi_worker_safety_check_passed", INFO)
RUNTIME_CLEANUP_TASK_FAILED = define(
    "runtime_cleanup_task_failed", WARNING, required={"cleanup_step"}
)
RUNTIME_CLEANUP_STEP_TIMED_OUT = define(
    "runtime_cleanup_step_timed_out", WARNING, required={"cleanup_step"}
)
RUNTIME_CLEANUP_STEP_FAILED = define(
    "runtime_cleanup_step_failed", WARNING, required={"cleanup_step"}
)
STARTUP_BINDINGS_VERIFIED = define("startup_bindings_verified", INFO)
STARTUP_COMPLETED = define(
    "startup_completed",
    INFO,
    required={"startup_duration_ms", "provider_state", "auth_mode"},
    system=True,
)
SHUTDOWN_STARTED = define(
    "shutdown_started", INFO, required={"uptime_seconds"}, system=True
)
RESYNC_SNAPSHOT_BUILD_FAILED = define(
    "resync_snapshot_build_failed", WARNING, required={"conversation_id"}
)
REDIS_DISABLED = define("redis_disabled", INFO)
REDIS_KV_CONNECTED = define("redis_kv_connected", INFO)
REDIS_KV_CONNECTION_FAILED = define("redis_kv_connection_failed", WARNING)
REDIS_STREAMS_CONNECTED = define("redis_streams_connected", INFO)
REDIS_STREAMS_CONNECTION_FAILED = define("redis_streams_connection_failed", WARNING)
LEADER_ELECTION_ENABLED = define("leader_election_enabled", INFO)
ORCHESTRATOR_PROJECTION_NUDGE_FAILED = define(
    "orchestrator_projection_nudge_failed", WARNING
)
ORCHESTRATOR_RUNTIME_COMPOSED = define("orchestrator_runtime_composed", INFO)
ORCHESTRATOR_INGRESS_ADAPTER_BOUND = define("orchestrator_ingress_adapter_bound", INFO)
SHUTDOWN_EXECUTION_TASKS_CANCELLED = define(
    "shutdown_execution_tasks_cancelled", INFO, required={"cancelled_tasks"}
)

# jobs

JOB_STARTED = define("job_started", INFO, required={"job", "interval_seconds"})
JOB_STOPPED = define("job_stopped", INFO, required={"job"})
JOB_ITERATION_FAILED = define(
    "job_iteration_failed", ERROR, required={"job"}, system=True
)
JOB_SKIPPED_NOT_LEADER = define(
    "job_skipped_not_leader", DEBUG, required={"job"}, system=True
)
JOB_RUN_COMPLETED = define(
    "job_run_completed", INFO, required={"job", "duration_ms"}, system=True
)
JOB_ALREADY_STARTED = define("job_already_started", WARNING, required={"job"})
JOB_START_SKIPPED = define("job_start_skipped", INFO, required={"job", "reason"})
ORCHESTRATOR_CANARY_THRESHOLD_BREACHED = define(
    "orchestrator_canary_threshold_breached",
    WARNING,
    required={"metric", "threshold", "observed"},
    system=True,
)
HITL_RECONCILIATION_SKIPPED = define(
    "hitl_reconciliation_skipped", WARNING, required={"reason"}
)
ORPHANED_UPLOADS_CLEANED = define(
    "orphaned_uploads_cleaned", INFO, required={"deleted_uploads"}
)

# orchestrator_composition

ORCHESTRATOR_RUN_RECOVERY_QUARANTINED = define(
    "orchestrator_run_recovery_quarantined",
    WARNING,
    required={"run_id", "quarantine_reason", "failure_count"},
)
ORCHESTRATOR_RUN_RECOVERY_CONFLICT_RETRIED = define(
    "orchestrator_run_recovery_conflict_retried",
    DEBUG,
    required={"run_id", "failure_count"},
)
ORCHESTRATOR_RUN_RECOVERY_FAILED = define(
    "orchestrator_run_recovery_failed",
    ERROR,
    required={"run_id", "failure_count"},
)
# A pass that found its Run ended stopped without writing; ids and statuses only.
ORCHESTRATOR_ENDED_RUN_PASS_STOPPED = define(
    "orchestrator_ended_run_pass_stopped",
    INFO,
    required={"run_id", "conversation_id", "run_status"},
)
ORCHESTRATOR_ENDED_RUN_EVENT_DROPPED = define(
    "orchestrator_ended_run_event_dropped",
    WARNING,
    required={"run_id", "conversation_id", "event_type", "run_status"},
)

# dal

REDIS_LOCK_OPERATION_FAILED = define(
    "redis_lock_operation_failed",
    WARNING,
    required={"operation", "lock_kind"},
    system=True,
)

OBSOLETE_INDEX_DROP_FAILED = define(
    "obsolete_index_drop_failed",
    WARNING,
    required={"collection_name", "index_name"},
)

# conversation

CONVERSATION_STORE_OPERATION_FAILED = define(
    "conversation_store_operation_failed", ERROR, required={"operation"}
)
CONVERSATION_DOCUMENT_PARSE_FAILED = define(
    "conversation_document_parse_failed", WARNING, required={"document_kind"}
)
TIMELINE_MESSAGE_PARSE_FAILED = define(
    "timeline_message_parse_failed",
    ERROR,
    required={"conversation_id", "message_id", "message_source"},
)
ROOM_TIMELINE_READ_FAILED = define(
    "room_timeline_read_failed", ERROR, required={"conversation_id"}
)
INDEX_READINESS_CHECK_FAILED = define(
    "index_readiness_check_failed",
    ERROR,
    required={"readiness_check", "issue_count"},
)
ROOM_EPOCH_ACTIVATION_FAILED = define(
    "room_epoch_activation_failed", ERROR, required={"conversation_id"}
)
ROOM_CREATION_COMPENSATION_FAILED = define(
    "room_creation_compensation_failed", WARNING, required={"conversation_id"}
)
ROOM_ACTIVITY_UPDATE_FAILED = define(
    "room_activity_update_failed", WARNING, required={"conversation_id"}
)
ROOM_DELETION_STEP_FAILED = define(
    "room_deletion_step_failed",
    WARNING,
    required={"conversation_id", "deletion_step"},
)
ROOM_EPOCH_DEACTIVATION_CONFLICT_DETECTED = define(
    "room_epoch_deactivation_conflict_detected",
    WARNING,
    required={"conversation_id", "deletion_id", "room_epoch"},
)
QUOTE_SNIPPET_CREATION_FAILED = define(
    "quote_snippet_creation_failed",
    ERROR,
    required={"conversation_id", "user_id", "client_request_id"},
)
QUOTE_SOURCE_LOOKUP_FAILED = define(
    "quote_source_lookup_failed", WARNING, required={"conversation_id", "run_id"}
)
QUOTE_DELETION_FAILED = define(
    "quote_deletion_failed",
    WARNING,
    required={"conversation_id", "quote_id", "client_request_id"},
)
QUOTE_DISPLAY_FIELDS_DISCARDED = define(
    "quote_display_fields_discarded",
    DEBUG,
    required={"conversation_id", "client_request_id", "field_names"},
)
MEMBERSHIP_AGENTS_FALLBACK_SELECTED = define(
    "membership_agents_fallback_selected", DEBUG, required={"user_id"}
)
MEMBERSHIP_AGENT_FIELDS_NOT_FOUND = define(
    "membership_agent_fields_not_found",
    WARNING,
    required={"agent_id", "missing_agent_fields"},
)
MENTIONS_DROPPED = define(
    "mentions_dropped",
    WARNING,
    required={"reason", "dropped_mention_count"},
)
TARGET_SCOPE_REJECTED = define(
    "target_scope_rejected", WARNING, required={"scope_source", "reason"}
)
TARGET_SCOPE_RESOLVED = define(
    "target_scope_resolved",
    INFO,
    required={"conversation_id", "scope_source", "candidate_count"},
)
TARGET_SCOPE_RESOLUTION_FAILED = define(
    "target_scope_resolution_failed",
    ERROR,
    required={"conversation_id", "scope_source"},
)
USER_MESSAGE_PERSIST_STARTED = define(
    "user_message_persist_started",
    INFO,
    required={
        "conversation_id",
        "user_id",
        "client_request_id",
        "target_group",
        "candidate_scope_mode",
        "selected_agent_count",
        "mentioned_agent_count",
        "message_char_count",
    },
)
USER_MESSAGE_PERSISTED = define(
    "user_message_persisted",
    INFO,
    required={"conversation_id", "message_id", "client_request_id", "target_group"},
)
FILE_REFERENCE_CLAIM_FAILED = define(
    "file_reference_claim_failed",
    WARNING,
    required={"conversation_id", "message_id", "client_request_id", "file_count"},
)
FILE_REFERENCE_RELEASE_FAILED = define(
    "file_reference_release_failed",
    WARNING,
    required={
        "conversation_id",
        "message_id",
        "client_request_id",
        "file_count",
        "release_reason",
    },
)
FILE_REFERENCE_COMMIT_FAILED = define(
    "file_reference_commit_failed",
    WARNING,
    required={"conversation_id", "message_id", "client_request_id", "file_count"},
)
MESSAGE_PREFLIGHT_SCOPE_RESOLVED = define(
    "message_preflight_scope_resolved",
    INFO,
    required={
        "conversation_id",
        "message_id",
        "client_request_id",
        "target_group",
        "candidate_count",
        "auto_assign",
    },
)
ORCHESTRATION_ENVELOPE_PREPARED = define(
    "orchestration_envelope_prepared",
    INFO,
    required={"conversation_id", "message_id", "client_request_id", "candidate_count"},
)
ORCHESTRATION_ENVELOPE_PERSIST_FAILED = define(
    "orchestration_envelope_persist_failed",
    WARNING,
    required={"conversation_id", "message_id", "client_request_id"},
)
MESSAGE_PREFLIGHT_FAILED = define(
    "message_preflight_failed",
    WARNING,
    required={"conversation_id", "message_id", "client_request_id", "canceled"},
)
MESSAGE_PREFLIGHT_COMPLETED = define(
    "message_preflight_completed",
    INFO,
    required={
        "conversation_id",
        "message_id",
        "client_request_id",
        "preflight_outcome",
    },
)
HITL_PROJECTION_VERIFICATION_FAILED = define(
    "hitl_projection_verification_failed",
    WARNING,
    required={"conversation_id", "message_id", "hitl_request_id"},
)
ARTIFACT_APPEND_SKIPPED = define(
    "artifact_append_skipped", WARNING, required={"message_id", "reason"}
)

# diagnostics

# A checkout's backend could not write its machine handoff file privately;
# reason is "not_private" or the exception class name. The machine-only routes
# then refuse every token.
MACHINE_HANDOFF_UNAVAILABLE = define(
    "machine_handoff_unavailable", WARNING, required={"reason"}
)

# reason is the exception class name; the store is then not started.
DIAGNOSTICS_STORE_UNAVAILABLE = define(
    "diagnostics_store_unavailable", WARNING, required={"reason"}
)

# delivery

# The client event stream found a seq still missing after its wait and filled
# it with a skipped tombstone; a writer that still arrives appends again.
ROOM_EVENT_HOLE_SEALED = define(
    "room_event_hole_sealed", WARNING, required={"conversation_id", "room_seq"}
)

DELIVERY_COMPLETED = define(
    "delivery_completed",
    INFO,
    required={
        "conversation_id",
        "message_id",
        "outcome",
        "terminal_kind",
        "duration_ms",
    },
)
CANONICAL_FINAL_CONFLICT_IGNORED = define(
    "canonical_final_conflict_ignored", WARNING, required={"message_id", "run_id"}
)
# reason is "draining", "subscription_limit" or "subscribe_failed".
SSE_SUBSCRIPTION_REFUSED = define(
    "sse_subscription_refused",
    WARNING,
    required={"conversation_id", "reason"},
    system=True,
)
TERMINAL_DEDUP_REDIS_OPERATION_TIMED_OUT = define(
    "terminal_dedup_redis_operation_timed_out",
    WARNING,
    required={"operation", "timeout_seconds"},
)

# execution

PENDING_HITL_LOOKUP_FAILED = define(
    "pending_hitl_lookup_failed", WARNING, required={"conversation_id"}
)
PREFLIGHT_STATUS_EMISSION_FAILED = define(
    "preflight_status_emission_failed",
    WARNING,
    required={"conversation_id", "status_stage"},
)
PREFLIGHT_CLEANUP_FAILED = define(
    "preflight_cleanup_failed", WARNING, required={"conversation_id"}
)
ORCHESTRATION_TASK_FAILED = define(
    "orchestration_task_failed", ERROR, required={"message_id"}
)
ROOM_CLAIM_DROPPED = define(
    "room_claim_dropped", WARNING, required={"conversation_id", "user_message_id"}
)
UNSTARTED_SEND_FAILED = define(
    "unstarted_send_failed", WARNING, required={"conversation_id", "user_message_id"}
)
UNSTARTED_SEND_CHECK_FAILED = define(
    "unstarted_send_check_failed",
    WARNING,
    required={"conversation_id", "user_message_id"},
)
# The startup step that cancels the chat Runs a model loop still holds open
# could not cancel one Run; the step goes on with the others.
MODEL_LOOP_RUN_UPGRADE_SKIPPED = define(
    "model_loop_run_upgrade_skipped", WARNING, required={"run_id", "error_class"}
)
MODEL_LOOP_RUNS_ENDED_AT_UPGRADE = define(
    "model_loop_runs_ended_at_upgrade",
    INFO,
    required={"requested", "already_canceling", "left_finalizing", "skipped"},
)
HELD_RUN_UPGRADE_SKIPPED = define(
    "held_run_upgrade_skipped", WARNING, required={"run_id", "error_class"}
)
HELD_RUNS_ENDED_AT_UPGRADE = define(
    "held_runs_ended_at_upgrade", INFO, required={"requested", "skipped"}
)
ROOM_MEMORY_COLLECTIONS_DROPPED = define("room_memory_collections_dropped", INFO)
ORCHESTRATION_FAILURE_RUN_LOOKUP_FAILED = define(
    "orchestration_failure_run_lookup_failed", WARNING, required={"message_id"}
)
ORCHESTRATION_STATUS_EMISSION_FAILED = define(
    "orchestration_status_emission_failed",
    WARNING,
    required={"message_id", "status"},
)
CLIENT_REQUEST_ID_RESOLUTION_FAILED = define(
    "client_request_id_resolution_failed", WARNING, required={"message_id"}
)
ORCHESTRATOR_LIFECYCLE_LISTENER_FAILED = define(
    "orchestrator_lifecycle_listener_failed", WARNING
)
RUN_CANCELLATION_RECONCILIATION_DEFERRED = define(
    "run_cancellation_reconciliation_deferred",
    WARNING,
    required={"run_id", "conversation_id"},
)
RUN_CANCELLATION_CLEANUP_FAILED = define(
    "run_cancellation_cleanup_failed",
    WARNING,
    required={"run_id", "conversation_id"},
)
HITL_WAKE_OBSERVATION_READ_FAILED = define(
    "hitl_wake_observation_read_failed", WARNING, required={"call_record_id"}
)
HITL_WAKE_OBSERVATION_PROCESSING_FAILED = define(
    "hitl_wake_observation_processing_failed",
    WARNING,
    required={"call_record_id", "observation_id"},
)
INTERRUPTED_RUN_SETTLEMENT_FAILED = define(
    "interrupted_run_settlement_failed", WARNING, required={"run_id"}
)
ORCHESTRATOR_PROJECTION_FAILED = define(
    "orchestrator_projection_failed",
    WARNING,
    required={"run_id", "conversation_id", "intent_id", "intent_kind"},
)
# The final message projection could not keep a completed Run's returned files
# for its message; the projection goes on, and the daily sweep may remove them.
RUN_FILES_KEEP_FAILED = define("run_files_keep_failed", WARNING, required={"run_id"})
# A stored passthrough Run whose projected step result does not parse; it is
# left out of the step results read.
STEP_RESULT_PARSE_FAILED = define(
    "step_result_parse_failed", WARNING, required={"run_id"}
)
INVALID_RUN_DOCUMENT_SKIPPED = define(
    "invalid_run_document_skipped",
    ERROR,
    required={
        "document_kind",
        "run_id",
        "validation_fingerprint",
        "validation_errors",
    },
)
AGENT_CALL_COUNT_FAILED = define(
    "agent_call_count_failed", WARNING, required={"agent_id", "state"}
)
REMOTE_CANCELLATION_FAILED = define(
    "remote_cancellation_failed", WARNING, required={"call_record_id"}
)
HITL_ANSWER_RECONCILE_DEFERRED = define(
    "hitl_answer_reconcile_deferred", WARNING, required={"call_record_id"}
)
HITL_CONTINUATION_RECOVERY_DEFERRED = define(
    "hitl_continuation_recovery_deferred", WARNING, required={"call_record_id"}
)
# Writing or finalizing the failure of a call whose Agent asked again a
# question the call moved past (#332) met a recoverable checkpoint error;
# call recovery releases the call for a later pass. Only the exception's
# class name is logged.
A2A_QUESTION_REPEATED_FAILURE_DEFERRED = define(
    "a2a_question_repeated_failure_deferred",
    WARNING,
    required={"call_record_id", "error_type"},
)
# The observations phase took a refused continuation's failure row between
# the call's failure CAS and its outcome mark; it delivers the row.
HITL_CONTINUATION_FAILURE_ROW_TAKEN = define(
    "hitl_continuation_failure_row_taken",
    WARNING,
    required={"call_record_id", "observation_id"},
)
# The observations phase took a terminal row between the call CAS and its
# outcome mark: a terminal answer's row in the live executor, or a repeated
# question's failure row (#332) at any site that writes one; it finishes the
# row.
A2A_EXECUTOR_OUTCOME_ROW_TAKEN = define(
    "a2a_executor_outcome_row_taken",
    WARNING,
    required={"call_record_id", "observation_id"},
)
HITL_CONTINUATION_CLAIM_REJECTED = define(
    "hitl_continuation_claim_rejected",
    WARNING,
    required={"call_record_id", "state_version", "current_state_version"},
)
RUN_RECOVERY_SCHEDULE_FAILED = define(
    "run_recovery_schedule_failed", ERROR, required={"run_id", "conversation_id"}
)
RUN_QUESTION_CLOSEOUT_FAILED = define(
    "run_question_closeout_failed",
    WARNING,
    required={"run_id", "conversation_id"},
)
# The closeout of a Run that ended failed: an open Agent call stayed open
# (call recovery closes it), or the remote cancels of the parked calls the
# ending closed could not be sent (they are not retried).
RUN_CALL_CLOSEOUT_FAILED = define(
    "run_call_closeout_failed",
    WARNING,
    required={"run_id", "conversation_id"},
)
# Call recovery met an open call whose Run had already ended and closed it.
# ``call_state`` is the call's final state, which a concurrent winner may have
# written first.
A2A_CALL_CLOSED_FOR_ENDED_RUN = define(
    "a2a_call_closed_for_ended_run",
    INFO,
    required={"call_record_id", "run_id", "run_status", "call_state"},
)
# A follow-up after an acknowledged answer failed; the recovery cycle polls
# the call as before.
HITL_CONTINUATION_FOLLOW_UP_FAILED = define(
    "hitl_continuation_follow_up_failed", WARNING, required={"call_record_id"}
)
# A client's reply is committed on the Agent call; its kick sends it.
REPLY_COMMITTED = define(
    "reply_committed",
    INFO,
    required={"conversation_id", "interaction_id", "reply_id", "call_record_id"},
)
# A reply's kick failed to send or to deliver the response; continuation
# recovery or the observations phase finishes the call.
REPLY_KICK_FAILED = define("reply_kick_failed", WARNING, required={"call_record_id"})
# A reply's kick was not started (one is queued for its command, too many are
# queued, or shutdown began), or it found the reply already sent. Continuation
# recovery sends, or inspects, the reply.
REPLY_KICK_SKIPPED = define(
    "reply_kick_skipped", INFO, required={"call_record_id", "reason"}
)
RUN_PASS_END_HOOK_FAILED = define(
    "run_pass_end_hook_failed", WARNING, required={"run_id", "conversation_id"}
)
A2A_RECOVERY_PHASE_FAILED = define(
    "a2a_recovery_phase_failed", ERROR, required={"phase"}
)
RECOVERY_CYCLE_COMPLETED = define(
    "recovery_cycle_completed",
    INFO,
    required={"failed_phases", "phase_count", "duration_ms"},
    system=True,
)

# llm_gateway

PROVIDER_CONFIG_RELOADED = define(
    "provider_config_reloaded", INFO, required={"provider_state"}, system=True
)
PROVIDER_CONFIG_RELOAD_FAILED = define(
    "provider_config_reload_failed", WARNING, required={"reason"}, system=True
)
PROVIDER_CONFIG_REFRESH_FAILED = define("provider_config_refresh_failed", WARNING)
PROVIDER_LISTENER_FAILED = define("provider_listener_failed", WARNING)
OAUTH_CALLBACK_LISTENER_START_FAILED = define(
    "oauth_callback_listener_start_failed", INFO
)
OAUTH_CODE_EXCHANGE_FAILED = define("oauth_code_exchange_failed", WARNING)

# local_agents

LOCAL_AGENT_DISCOVERY_CYCLE_FAILED = define(
    "local_agent_discovery_cycle_failed", ERROR, required={"trigger"}
)
LOCAL_AGENTS_DEACTIVATED = define(
    "local_agents_deactivated", INFO, required={"deactivated_count"}, system=True
)
LOCAL_AGENT_RECORDS_PRUNED = define(
    "local_agent_records_pruned", INFO, required={"pruned_record_count"}
)

# client

CLIENT_LAST_USE_WRITE_FAILED = define(
    "client_last_use_write_failed", WARNING, required={"client_id"}
)
# Once at startup: other machines can reach the port, and a request without a
# client token is accepted.
CLIENT_TOKEN_NOT_REQUIRED_ON_PUBLIC_LISTENER = define(
    "client_token_not_required_on_public_listener", WARNING, system=True
)

# session

# At each start: the Sessions of 0.2.19 to 0.4.10 that this one copied, and the
# requests it copied of them.
RELEASED_SESSIONS_COPIED = define(
    "released_sessions_copied", INFO, required={"sessions", "requests"}, system=True
)
# Once for a page of a Session's requests: how many could not be read. Each is a
# failed Step now. ``requests`` is null when the Session's own record could not be
# read: it is not copied. ``stored_id`` is the old record's ``_id``.
RELEASED_SESSION_UNREADABLE = define(
    "released_session_unreadable",
    ERROR,
    required={"session_id", "stored_id", "requests"},
)
SESSION_ORPHAN_CONTAINER_DELETE_FAILED = define(
    "session_orphan_container_delete_failed",
    WARNING,
    required={"session_id", "conversation_id"},
)
SESSION_MEMBER_ADD_FAILED = define(
    "session_member_add_failed", WARNING, required={"session_id", "agent_id"}
)
# The close could not cancel one of its steps; the close stays pending.
SESSION_CLOSE_STEP_CANCEL_FAILED = define(
    "session_close_step_cancel_failed",
    WARNING,
    required={"session_id", "user_message_id"},
)
# The close sweep could not finish one session's close; it retries next cycle.
SESSION_CLOSE_FINISH_FAILED = define(
    "session_close_finish_failed", WARNING, required={"session_id"}
)
# The first step could not name its untitled session; the step still runs.
SESSION_TITLE_SET_FAILED = define(
    "session_title_set_failed", WARNING, required={"session_id"}
)
# The sweep could not finish one session's delete; it retries next cycle.
SESSION_DELETE_FINISH_FAILED = define(
    "session_delete_finish_failed", WARNING, required={"session_id"}
)
# A client's file could not be stored in its Session, or its container could
# not be created first; the client gets file_store_unavailable.
SESSION_FILE_ADD_FAILED = define(
    "session_file_add_failed", WARNING, required={"session_id"}
)
# The engine failed to cancel a step its client canceled.
SESSION_STEP_CANCEL_FAILED = define(
    "session_step_cancel_failed", WARNING, required={"session_id", "step_id"}
)
# The check rules could not be read for a step; the step ends failed and no
# agent is called.
SESSION_RULE_CHECK_FAILED = define(
    "session_rule_check_failed",
    ERROR,
    required={"session_id", "client_request_id", "agent_id"},
)
# The owner's question of a waiting step was not created, or not withdrawn;
# the sweep tries again.
SESSION_RULE_ASK_FAILED = define(
    "session_rule_ask_failed",
    ERROR,
    required={"session_id", "client_request_id"},
)
# The start or the end of a step the owner's rules held failed; the sweep
# tries again.
SESSION_OWNER_WAIT_FAILED = define(
    "session_owner_wait_failed",
    WARNING,
    required={"session_id", "client_request_id"},
)
# A client answered a question of its session.
SESSION_QUESTION_ANSWERED = define(
    "session_question_answered",
    INFO,
    required={"session_id", "question_id", "client_id"},
)
# Execution could not deliver or apply a client's answer.
SESSION_CLIENT_ANSWER_FAILED = define(
    "session_client_answer_failed",
    WARNING,
    required={"conversation_id", "interaction_id"},
)
SESSION_QUESTION_ANSWER_FAILED = define(
    "session_question_answer_failed",
    WARNING,
    required={"session_id", "question_id", "client_id"},
)
# A reply could not be committed or recorded; the client gets 503.
SESSION_QUESTION_REPLY_FAILED = define(
    "session_question_reply_failed",
    WARNING,
    required={"conversation_id", "interaction_id"},
)
SESSION_QUESTION_STATUS_UNKNOWN = define(
    "session_question_status_unknown",
    WARNING,
    required={"question_id", "status"},
)
SESSION_EVENTS_QUESTION_READ_FAILED = define(
    "session_events_question_read_failed",
    WARNING,
    required={"session_id"},
)
SESSION_QUESTIONS_READ_FAILED = define(
    "session_questions_read_failed", WARNING, required={"session_id"}
)
# A step's results (its returned files and error) could not be read.
SESSION_RESULTS_READ_FAILED = define(
    "session_results_read_failed", WARNING, required={"session_id"}
)
# A file a step's agent returned is no longer in the file store (the daily
# sweep may have removed it); debug, since every later read meets it again.
SESSION_REPLY_FILE_MISSING = define(
    "session_reply_file_missing",
    DEBUG,
    required={"session_id", "step_id", "file_id"},
)
# The client event stream. ``after`` is the integer cursor; ``reason`` of an
# end is the stream_end reason, ``disconnected`` or ``failed``.
SESSION_EVENTS_STREAM_OPENED = define(
    "session_events_stream_opened",
    INFO,
    required={"session_id", "client_id", "after"},
)
SESSION_EVENTS_STREAM_ENDED = define(
    "session_events_stream_ended",
    INFO,
    required={"session_id", "client_id", "reason", "events_sent", "duration_ms"},
)
# A refusal before the Session check names no session.
SESSION_EVENTS_STREAM_REFUSED = define(
    "session_events_stream_refused", WARNING, required={"reason", "client_id"}
)
# The re-check of the stream's caller raised; three in a row end the stream.
SESSION_EVENTS_CALLER_CHECK_FAILED = define(
    "session_events_caller_check_failed",
    WARNING,
    required={"session_id", "client_id"},
)
# A close's or delete's wake-up of the Session's streams raised; their next
# heartbeat sees it.
SESSION_EVENTS_WAKE_FAILED = define(
    "session_events_wake_failed", WARNING, required={"session_id"}
)
# The stream failed, or its wake-up listener failed to close as it ended.
SESSION_EVENTS_STREAM_FAILED = define(
    "session_events_stream_failed", WARNING, required={"session_id"}
)

# The step path. A call's end names its code; ``error_class`` only for
# ``agent_call_error``. A dropped write names its change (``open``, ``send``,
# ``cancel``, ``close``, ``delete``, ``task_id``, ``end``, ``start_pass``) and why
# (``lost`` or ``failed``); a cancel's, a task id's, an end's and a start pass's also
# name ``step_id`` and ``call_id``.
STEP_CALL_ENDED = define(
    "step_call_ended",
    INFO,
    required={"session_id", "step_id", "call_id", "state", "code", "duration_ms"},
)
STEP_WRITE_DROPPED = define(
    "step_write_dropped", WARNING, required={"session_id", "change", "why"}
)
# A File's bytes could not be written, read or deleted. ``operation`` is
# ``write``, ``read`` or ``delete``; never the file's name or type.
FILE_BYTES_FAILED = define(
    "file_bytes_failed", WARNING, required={"file_id", "operation"}
)
# The bytes of a stored File are gone, or are not the ones it stored.
FILE_BYTES_MISSING = define("file_bytes_missing", WARNING, required={"file_id"})
# A read of the step store failed; the request answered 503.
STEP_READ_FAILED = define("step_read_failed", WARNING, required={"session_id", "read"})
# A call that a send or an approval created, or an answer resumed, was not started:
# ``shutting_down`` (it waits for the next start pass) or ``stopped`` (a cancel,
# close or delete came before the start).
STEP_CALL_NOT_STARTED = define(
    "step_call_not_started",
    WARNING,
    required={"session_id", "step_id", "call_id", "reason"},
)
# The agent of a Step that ended while it waited could not be told: its card could
# not be fetched. Nothing is retried.
STEP_AGENT_NOT_TOLD = define(
    "step_agent_not_told",
    WARNING,
    required={"session_id", "step_id", "call_id", "error_class"},
)
# The calls the last process left running: how many failed ``interrupted``, and how
# many have a task that Hybro goes on reading.
STEP_START_PASS_FINISHED = define(
    "step_start_pass_finished", INFO, required={"interrupted", "followed"}
)

del define
