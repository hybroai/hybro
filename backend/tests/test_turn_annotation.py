from types import SimpleNamespace

import pytest

from chat.orchestrator.contracts.text import (
    _human_size,
    build_turn_content,
    extract_message_attachments,
    extract_raw_message_text,
)
from models.room import UserAttachment


class TestHumanSize:
    def test_bytes(self):
        assert _human_size(512) == "512B"

    def test_kilobytes(self):
        assert _human_size(245 * 1024) == "245KB"

    def test_megabytes(self):
        assert _human_size(int(1.2 * 1024 * 1024)) == "1.2MB"

    def test_zero(self):
        assert _human_size(0) == "0B"


def _make_attachment(name="photo.png", mime="image/png", size=245760):
    return UserAttachment(
        file_id="f1",
        s3_key="uploads/r/f1/photo.png",
        mime_type=mime,
        file_name=name,
        size_bytes=size,
    )


class TestBuildTurnContent:
    def test_text_only(self):
        assert build_turn_content("hello", None) == "hello"

    def test_empty_text_no_attachments(self):
        assert build_turn_content("", None) == ""

    def test_single_attachment(self):
        result = build_turn_content("hello", [_make_attachment()])
        assert "[Attachments: photo.png (image/png, 240KB)]" in result
        assert result.startswith("hello\n")

    def test_multiple_attachments(self):
        atts = [
            _make_attachment("a.png", "image/png", 1024),
            _make_attachment("b.pdf", "application/pdf", 2 * 1024 * 1024),
        ]
        result = build_turn_content("text", atts)
        assert "a.png" in result
        assert "b.pdf" in result

    def test_empty_text_with_attachments(self):
        result = build_turn_content("", [_make_attachment()])
        assert result.startswith("\n[Attachments:")

    def test_empty_attachments_list(self):
        assert build_turn_content("hello", []) == "hello"

    def test_a_stored_attachment_document(self):
        stored = {
            "file_name": "spec.pdf",
            "mime_type": "application/pdf",
            "size_bytes": 2048,
            "url": "https://example.test/spec.pdf",
        }
        assert build_turn_content("hello", [stored]) == (
            "hello\n[Attachments: spec.pdf (application/pdf, 2KB)]"
        )

    def test_an_attachment_that_names_nothing(self):
        for attachment in ({}, SimpleNamespace()):
            assert build_turn_content("hello", [attachment]) == (
                "hello\n[Attachments: attachment (unknown type, unknown size)]"
            )


class TestStoredMessageText:
    @pytest.mark.parametrize(
        ("content", "text"),
        [
            ("hello", "hello"),
            ({"message_text": "hello"}, "hello"),
            ({"message_text": " ", "response_text": "an answer"}, "an answer"),
            ({"text": "plain"}, "plain"),
            (None, ""),
            ({}, ""),
            (["b", 1], '["b", 1]'),
        ],
    )
    def test_the_text_of_a_message(self, content, text):
        assert extract_raw_message_text(content) == text

    @pytest.mark.parametrize(
        ("content", "attachments"),
        [
            ({"attachments": [{"file_id": "f1"}]}, [{"file_id": "f1"}]),
            ({"attachments": None}, None),
            ({}, None),
            ("hello", None),
        ],
    )
    def test_the_attachments_of_a_message(self, content, attachments):
        assert extract_message_attachments(content) == attachments
