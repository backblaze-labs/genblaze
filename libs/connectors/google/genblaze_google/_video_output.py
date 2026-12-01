"""Shared local video output for Veo and Gemini Omni: hardened write + asset shape.

Both providers receive video bytes (inline on Vertex, via the Files API on the
Gemini API) and expose them as a local ``file://`` asset so
``ObjectStorageSink`` can upload to B2 without Google credentials (#263). The
path and write rules carry the #284 traversal / overwrite hardening, so they
live here once rather than being re-derived per provider.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

from genblaze_core._utils import local_file_url
from genblaze_core.exceptions import ProviderError
from genblaze_core.models.asset import Asset, AudioMetadata, Track, VideoMetadata
from genblaze_core.models.enums import ProviderErrorCode
from genblaze_core.models.step import Step


def video_output_path(step: Step, index: int, output_dir: Path | None) -> Path:
    """Pick the local path for the ``index``-th generated video of ``step``.

    With ``output_dir`` set, files are indexed by position so multi-video
    responses don't collide; otherwise a unique tempfile is created.

    ``step.step_id`` only *defaults* to a UUID — a ``Step`` built or
    deserialized with an explicit ``step_id`` could otherwise carry ``../``
    traversal or an absolute path into the filename (#284). It is parsed as
    a UUID and the name built from the canonical value, then the result is
    checked to resolve directly under ``output_dir``.
    """
    if output_dir:
        output_dir.mkdir(parents=True, exist_ok=True)
        try:
            parsed_id = uuid.UUID(step.step_id)
        except (ValueError, AttributeError, TypeError) as exc:
            raise ProviderError(
                f"Invalid step_id for video output path: {step.step_id!r}",
                error_code=ProviderErrorCode.INVALID_INPUT,
            ) from exc
        candidate = output_dir / f"{parsed_id}_{index}.mp4"
        if candidate.resolve().parent != output_dir.resolve():
            raise ProviderError(
                "Resolved video output path escapes output_dir",
                error_code=ProviderErrorCode.INVALID_INPUT,
            )
        return candidate
    fd, tmp = tempfile.mkstemp(suffix=".mp4")
    os.close(fd)
    return Path(tmp)


def write_new_video_file(path: Path, data: bytes, *, exclusive: bool = True) -> None:
    """Write ``data`` to ``path`` without following symlinks or overwriting.

    ``Path.write_bytes`` follows existing symlinks and silently overwrites the
    target, which combined with an attacker-controlled ``step_id`` is the
    cross-job overwrite in #284. ``O_EXCL`` refuses a pre-existing name (file
    or symlink); ``O_NOFOLLOW`` refuses to traverse a symlink.

    ``exclusive=False`` is for the tempfile fallback only: ``mkstemp`` already
    created that file atomically, so ``O_EXCL`` would reject it.

    ``O_NOFOLLOW`` is POSIX-only, so it is read via ``getattr`` and degrades
    to "no symlink guard" on Windows rather than breaking video output.
    """
    flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    if exclusive:
        flags |= os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise ProviderError(
            f"Refusing to write video output to {path}: {exc}",
            error_code=ProviderErrorCode.INVALID_INPUT,
        ) from exc
    try:
        # A buffered writer loops until every byte lands; a bare os.write may
        # write only part of a large video and return the short count.
        fh = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        raise
    try:
        with fh:
            fh.write(data)
    except OSError as exc:
        # The open succeeded, so the file is ours on both paths (O_EXCL created
        # it, or mkstemp did). Remove the partial file so a retry isn't refused
        # by O_EXCL and a tempfile doesn't leak.
        path.unlink(missing_ok=True)
        raise ProviderError(
            f"Failed writing video output to {path}: {exc}",
            error_code=ProviderErrorCode.UNKNOWN,
        ) from exc


def persist_videos(step: Step, videos: list[bytes], output_dir: Path | None) -> list[str]:
    """Write every generated video under the hardened rules, or none of them.

    Returns one ``file://`` URL per video, in order. If any write fails, the
    files this call already wrote are removed, so a retried ``fetch_output``
    doesn't trip ``O_EXCL`` on its own earlier output. A path the write
    refused (pre-existing file or symlink) was never ours and is left alone.
    """
    written: list[Path] = []
    try:
        for i, data in enumerate(videos):
            path = video_output_path(step, i, output_dir)
            write_new_video_file(path, data, exclusive=bool(output_dir))
            written.append(path)
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise
    return [local_file_url(path.resolve()) for path in written]


def video_asset(url: str, step: Step, has_audio: bool) -> Asset:
    """Build a generated-video asset; audio-capable models get a video + audio track pair."""
    video_meta: dict[str, Any] = {"has_audio": has_audio}
    if "resolution" in step.params:
        video_meta["resolution"] = step.params["resolution"]
    asset = Asset(url=url, media_type="video/mp4")
    asset.video = VideoMetadata(**video_meta)
    if has_audio:
        asset.tracks = [
            Track(kind="video", codec="h264"),
            Track(kind="audio", codec="aac", label="generated-audio"),
        ]
        asset.audio = AudioMetadata(codec="aac")
    return asset
