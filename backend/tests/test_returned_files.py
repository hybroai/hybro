"""``execution.files``: an agent's returned file parts as bytes."""

from __future__ import annotations

import asyncio

import pytest

from a2a_adapter import artifact_storage
from execution.files import ReturnedFile, ReturnedFileUnusable, read_files


def _file(**fields) -> dict:
    return {"name": "a.csv", "mimeType": "text/csv", "bytes": None, "uri": None} | (
        fields
    )


async def test_inline_bytes_are_decoded_in_order():
    assert await read_files(
        [_file(bytes="YQ=="), _file(bytes="", name=None, mimeType=None)]
    ) == [
        ReturnedFile("a.csv", "text/csv", b"a"),
        # An empty file is a file.
        ReturnedFile(None, None, b""),
    ]


@pytest.mark.parametrize(
    "file", [{}, _file(), _file(uri=""), _file(bytes="not base64")]
)
async def test_a_part_without_usable_content(file):
    with pytest.raises(ReturnedFileUnusable):
        await read_files([file])


@pytest.mark.parametrize(
    "error", [ValueError("refused"), TimeoutError(), TimeoutError()]
)
async def test_every_fetch_failure_is_the_one_error(monkeypatch, error):
    async def fetch(uri):
        raise error

    monkeypatch.setattr(artifact_storage, "fetch_remote_file", fetch)
    with pytest.raises(ReturnedFileUnusable) as raised:
        await read_files([_file(uri="https://files.example/a")])
    assert raised.value.__cause__ is error


async def test_a_cancel_passes_through(monkeypatch):
    async def fetch(uri):
        raise asyncio.CancelledError

    monkeypatch.setattr(artifact_storage, "fetch_remote_file", fetch)
    with pytest.raises(asyncio.CancelledError):
        await read_files([_file(uri="https://files.example/a")])


async def test_the_limits(monkeypatch):
    monkeypatch.setattr(artifact_storage, "MAX_FILE_RAW_BYTES", 3)
    monkeypatch.setattr(artifact_storage, "MAX_TOTAL_RAW_BYTES", 5)
    assert len(await read_files([_file(bytes="YWFh"), _file(bytes="YWE=")])) == 2
    assert len(await read_files([_file(bytes="")] * 20)) == 20
    for files in (
        [_file(bytes="YWFhYQ==")],
        [_file(bytes="YWFh"), _file(bytes="YWFh")],
        [_file(bytes="")] * 21,
    ):
        with pytest.raises(ReturnedFileUnusable) as raised:
            await read_files(files)
        assert isinstance(
            raised.value.__cause__, artifact_storage.ArtifactSizeLimitError
        )
