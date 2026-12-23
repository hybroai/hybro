"""The chat orchestrator's resource catalog."""

from __future__ import annotations

from chat.orchestrator.contracts import resources as catalog


def test_user_text_becomes_a_context_ref():
    source = catalog.ResourceCatalogSource(
        user_message_id="msg-1", user_text="Buy cyber insurance for Acme."
    )
    entries = catalog.assemble_resource_catalog(source)
    assert entries == [
        type(entries[0])(
            ref_id="ctx:message:msg-1",
            kind="context",
            source_message_id="msg-1",
            mime_type="text/plain",
            size_bytes=len(b"Buy cyber insurance for Acme."),
            content_digest=entries[0].content_digest,
        )
    ]
    assert entries[0].ref_id == catalog.user_text_ref_id("msg-1")
    assert entries[0].content_digest


def test_blank_user_text_is_not_registered():
    source = catalog.ResourceCatalogSource(user_message_id="msg-1", user_text="   ")
    assert catalog.assemble_resource_catalog(source) == []


def test_attachments_and_artifacts_are_registered_and_deduplicated():
    source = catalog.ResourceCatalogSource(
        user_message_id="msg-1",
        user_text="task",
        attachments=[
            catalog.AttachmentResource("file-1", "application/pdf", 100, "digest-a")
        ],
        artifact_refs=["https://host/file-9/content", "https://host/file-9/content"],
    )
    entries = catalog.assemble_resource_catalog(source)
    kinds = [(entry.kind, entry.ref_id) for entry in entries]
    assert kinds == [
        ("context", "ctx:message:msg-1"),
        ("attachment", "file-1"),
        ("artifact", "https://host/file-9/content"),
    ]
