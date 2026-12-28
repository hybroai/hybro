"""The container does not wire tracked-task notifications."""

from __future__ import annotations

import inspect


def test_container_no_longer_wires_tracked_task_notifications():
    import container

    source = inspect.getsource(container)

    for name in (
        "bind_notification_store",
        "bind_task_notification_runtime",
        "TaskUpdateNotifier",
        "task_notification_store",
        "bind_task_processing_status_emitter",
        "inspect_uncertain_hitl_command",
        "enable_task_tracking_on_message",
        "pending_continuation",
    ):
        assert name not in source, name
