"""Tests for the shared Veo / Omni local video write path (_video_output.py).

Symlink refusal and crafted step_id rejection (#284) are covered through both
providers' fetch_output tests; these pin the writer's own guarantees.
"""

from __future__ import annotations

import io
import os

import pytest
from genblaze_core.exceptions import ProviderError
from genblaze_core.models.enums import ProviderErrorCode
from genblaze_core.models.step import Step
from genblaze_google import _video_output
from genblaze_google._video_output import persist_videos, write_new_video_file


class _RawFd(io.RawIOBase):
    """Raw file over an fd whose writes go through ``os.write``, so tests can
    inject short writes or errors the same way for buffered and bare writers."""

    def __init__(self, fd: int):
        self._fd = fd

    def writable(self) -> bool:
        return True

    def write(self, b) -> int:
        return os.write(self._fd, bytes(b))

    def close(self) -> None:
        if not self.closed:
            os.close(self._fd)
        super().close()


@pytest.fixture
def raw_fd_writer(monkeypatch):
    monkeypatch.setattr(
        _video_output.os, "fdopen", lambda fd, *a, **k: io.BufferedWriter(_RawFd(fd))
    )


def test_write_lands_every_byte_despite_short_os_writes(tmp_path, monkeypatch, raw_fd_writer):
    """os.write may write part of a buffer; a bare os.write call would truncate."""
    real_write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real_write(fd, bytes(data)[:3]))
    path = tmp_path / "clip.mp4"
    payload = b"0123456789" * 10

    write_new_video_file(path, payload)

    assert path.read_bytes() == payload


def test_write_refuses_existing_file(tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"theirs")
    with pytest.raises(ProviderError, match="Refusing") as exc_info:
        write_new_video_file(path, b"ours")
    assert exc_info.value.error_code == ProviderErrorCode.INVALID_INPUT
    assert path.read_bytes() == b"theirs"


def test_failed_write_removes_the_partial_file(tmp_path, monkeypatch, raw_fd_writer):
    """A write that dies midway must not leave a file that blocks a retry."""

    def fail(fd, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "write", fail)
    path = tmp_path / "clip.mp4"
    with pytest.raises(ProviderError, match="No space left"):
        write_new_video_file(path, b"payload")
    assert not path.exists()


def test_failed_tempfile_write_removes_the_tempfile(tmp_path, monkeypatch, raw_fd_writer):
    """The mkstemp file is ours too; a failed write must not leak it into /tmp."""
    path = tmp_path / "tmp.mp4"
    path.touch()
    monkeypatch.setattr(os, "write", lambda fd, data: (_ for _ in ()).throw(OSError(28, "full")))
    with pytest.raises(ProviderError):
        write_new_video_file(path, b"payload", exclusive=False)
    assert not path.exists()


def test_persist_videos_removes_earlier_files_when_a_later_write_fails(tmp_path, monkeypatch):
    """All-or-nothing: a retry must not trip O_EXCL on files from the failed attempt."""
    step = Step(provider="google-omni", model="m", prompt="p")
    real_write = _video_output.write_new_video_file
    calls = {"n": 0}

    def fail_second(path, data, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ProviderError("disk full")
        real_write(path, data, **kwargs)

    monkeypatch.setattr(_video_output, "write_new_video_file", fail_second)
    with pytest.raises(ProviderError, match="disk full"):
        persist_videos(step, [b"a", b"b"], tmp_path)
    assert list(tmp_path.iterdir()) == []

    monkeypatch.setattr(_video_output, "write_new_video_file", real_write)
    urls = persist_videos(step, [b"a", b"b"], tmp_path)
    assert len(urls) == 2
    assert sorted(p.read_bytes() for p in tmp_path.iterdir()) == [b"a", b"b"]


def test_persist_videos_keeps_a_file_it_refused_to_overwrite(tmp_path):
    """Cleanup removes only files this call wrote, never a pre-existing one."""
    step = Step(provider="google-omni", model="m", prompt="p")
    theirs = tmp_path / f"{step.step_id}_1.mp4"
    theirs.write_bytes(b"theirs")
    with pytest.raises(ProviderError, match="Refusing"):
        persist_videos(step, [b"a", b"b"], tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == [theirs.name]
    assert theirs.read_bytes() == b"theirs"
