"""``execution.files``: an agent's returned file parts as bytes."""

from __future__ import annotations

import asyncio
import threading

import pytest

from a2a_adapter import artifact_storage
from execution import files as execution_files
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
    async def fetch(uri, limit):
        raise error

    monkeypatch.setattr(artifact_storage, "fetch_remote_file", fetch)
    with pytest.raises(ReturnedFileUnusable) as raised:
        await read_files([_file(uri="https://files.example/a")])
    assert raised.value.__cause__ is error


async def test_a_cancel_passes_through(monkeypatch):
    async def fetch(uri, limit):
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


async def test_all_the_files_share_one_deadline(monkeypatch):
    monkeypatch.setattr(execution_files, "READ_SECONDS", 0.1)
    fetched = []

    async def fetch(uri, limit):
        fetched.append(uri)
        await asyncio.sleep(0.06)
        return b"x", "text/plain"

    monkeypatch.setattr(artifact_storage, "fetch_remote_file", fetch)
    with pytest.raises(ReturnedFileUnusable) as raised:
        await read_files([_file(uri=f"https://files.example/{n}") for n in range(20)])
    assert isinstance(raised.value.__cause__, TimeoutError)
    assert len(fetched) < 5


async def test_a_file_gets_what_the_ones_before_left(monkeypatch):
    monkeypatch.setattr(artifact_storage, "MAX_FILE_RAW_BYTES", 4)
    monkeypatch.setattr(artifact_storage, "MAX_TOTAL_RAW_BYTES", 6)
    limits = []

    async def fetch(uri, limit):
        limits.append(limit)
        return b"abc", "text/plain"

    monkeypatch.setattr(artifact_storage, "fetch_remote_file", fetch)
    await read_files([_file(uri="https://files.example/a")] * 2)
    assert limits == [4, 3]
    # An empty file still fits when nothing is left.
    full = [_file(bytes="YWFh"), _file(bytes="YWFh")]
    assert len(await read_files([*full, _file(bytes="")])) == 3
    with pytest.raises(ReturnedFileUnusable):
        await read_files([*full, _file(bytes="YQ==")])


async def test_a_file_is_decoded_off_the_loop(monkeypatch):
    decode, threads = artifact_storage.decode_base64, []

    def noted(value, limit):
        threads.append(threading.get_ident())
        return decode(value, limit)

    monkeypatch.setattr(artifact_storage, "decode_base64", noted)
    await read_files([_file(bytes="YQ==")])
    assert threads != [threading.get_ident()]
