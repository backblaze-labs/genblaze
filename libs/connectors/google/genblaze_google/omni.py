"""GeminiOmniVideoProvider — adapter for Gemini Omni video generation.

Google shut down every Veo model on the Gemini API (veo-2.0/3.0 on
2026-06-30, the veo-3.1 previews on 2026-10-22); ``gemini-omni-*`` is the
Gemini API's video line now. It is called through the Interactions API,
not ``generate_videos``, so it gets its own provider rather than a Veo mode:

  client.interactions.create(background=True) → interactions.get(id) until
  terminal → download each video output

``background=True`` returns at once with an interaction id, which maps onto
genblaze's submit / poll / fetch_output contract and keeps ``resume()``
working from the id alone. Videos are requested with ``delivery: "uri"``
because inline base64 is capped at 4 MB, which a 10 s clip can exceed;
inline ``data`` is still decoded if the API returns it.

Gemini API only: the Files API download raises on a Vertex client.
Text-to-video only for now — image inputs need an SSRF-safe input fetch
shared across connectors first (see issue #41).

Docs: https://aistudio.google.com/docs/omni
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

from genblaze_core.exceptions import ProviderError
from genblaze_core.models.enums import Modality, ProviderErrorCode
from genblaze_core.models.step import Step
from genblaze_core.providers import (
    BaseProvider,
    DiscoverySupport,
    ModelRegistry,
    ModelSpec,
    ProviderCapabilities,
    RetryPolicy,
)
from genblaze_core.providers.retry import retry_after_from_response
from genblaze_core.runnable.config import RunnableConfig

from genblaze_google._client import GoogleClientMixin
from genblaze_google._errors import map_google_error
from genblaze_google._families import GOOGLE_OMNI_FAMILY, omni_duration
from genblaze_google._video_output import persist_videos, video_asset

_FALLBACK = ModelSpec(model_id="*", modality=Modality.VIDEO)

# Interaction.status values that end a job; anything else (in_progress, and
# 3.x's queued / idle / requires_continuation) is still running.
_TERMINAL_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "incomplete", "requires_action", "budget_exceeded"}
)


def _interaction_videos(interaction: Any) -> list[Any]:
    """Video items from an interaction, across google-genai output shapes.

    Up to 2.x the result is a flat ``outputs`` list; 3.x returns ``steps``
    and puts the result in the ``content`` of its ``model_output`` steps.
    """
    items = list(getattr(interaction, "outputs", None) or [])
    for step in getattr(interaction, "steps", None) or []:
        if getattr(step, "type", None) == "model_output":
            items.extend(getattr(step, "content", None) or [])
    return [item for item in items if getattr(item, "type", None) == "video"]


# google-genai release that added client.interactions (2025-12-11).
_MIN_SDK = "google-genai>=1.55"


class GeminiOmniVideoProvider(GoogleClientMixin, BaseProvider):
    """Provider adapter for Gemini Omni text-to-video (with native audio).

    Models match the ``google-omni`` family (``^gemini-omni-``). Current
    example: ``gemini-omni-1.2-flash``.

    Params: ``duration`` (3-15 s; ``duration_seconds`` is accepted as an
    alias), ``aspect_ratio`` (``16:9`` or ``9:16``) and ``resolution``
    (``360p``, ``720p``, ``1080p`` or ``4k``). Output is written to a local
    ``file://`` asset; use ObjectStorageSink to upload it.

    Args:
        api_key: Gemini API key. Falls back to GEMINI_API_KEY env var.
        poll_interval: Seconds between status polls (default 10).
        output_dir: Directory for locally saved video files (default
            system temp).
        models: Optional custom ``ModelRegistry`` — overrides the class default.
        retry_policy: Optional retry policy override.
        probe_cache_ttl: Per-instance probe-cache TTL.
        probe_cache_max_entries: Per-instance probe-cache size cap.
    """

    name = "google-omni"
    discovery_support = DiscoverySupport.PARTIAL
    """No per-modality catalog endpoint; ``client.models.get`` per slug is
    the authoritative liveness check (same probe as Veo and Gemini image)."""

    @classmethod
    def create_registry(cls) -> ModelRegistry:
        return ModelRegistry(provider_families=(GOOGLE_OMNI_FAMILY,), fallback=_FALLBACK)

    def get_capabilities(self) -> ProviderCapabilities:
        """Gemini Omni: text-to-video with native audio, 3-15 s."""
        return ProviderCapabilities(
            supported_modalities=[Modality.VIDEO],
            supported_inputs=["text"],
            max_duration=15.0,
            resolutions=["360p", "720p", "1080p", "4k"],
            models=self._models.known(),
            output_formats=["video/mp4"],
        )

    def __init__(
        self,
        api_key: str | None = None,
        *,
        poll_interval: float = 10.0,
        output_dir: str | Path | None = None,
        models: ModelRegistry | None = None,
        retry_policy: RetryPolicy | None = None,
        probe_cache_ttl: float | None = None,
        probe_cache_max_entries: int | None = None,
    ):
        super().__init__(
            models=models,
            retry_policy=retry_policy,
            probe_cache_ttl=probe_cache_ttl,
            probe_cache_max_entries=probe_cache_max_entries,
        )
        self.poll_interval = poll_interval
        self._api_key = api_key
        # Gemini API only, so no project. google-genai still selects Vertex
        # when GOOGLE_GENAI_USE_VERTEXAI is set; _interactions() rejects that.
        self._project = None
        self._location = "us-central1"
        self._output_dir = Path(output_dir) if output_dir else None
        self._client: Any = None

    def _interactions(self) -> Any:
        """Return ``client.interactions``, failing clearly on an unsupported client."""
        client = self._get_client()
        if getattr(client, "vertexai", False):
            raise ProviderError(
                "Gemini Omni is served on the Gemini API only, but this client targets "
                "Vertex AI (GOOGLE_GENAI_USE_VERTEXAI is set). Unset it and use a "
                "Gemini API key, or use VeoProvider(project=...) on Vertex.",
                error_code=ProviderErrorCode.INVALID_INPUT,
            )
        interactions = getattr(client, "interactions", None)
        if interactions is None:
            raise ProviderError(
                f"Gemini Omni needs the Interactions API; upgrade to {_MIN_SDK}.",
                error_code=ProviderErrorCode.INVALID_INPUT,
            )
        return interactions

    def _response_format(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Build the video ``response_format`` from the validated payload."""
        fmt: dict[str, Any] = {"type": "video", "delivery": "uri"}
        if "duration" in payload:
            fmt["duration"] = omni_duration(payload["duration"])
        for key in ("aspect_ratio", "resolution"):
            if key in payload:
                fmt[key] = payload[key]
        return fmt

    def submit(self, step: Step, config: RunnableConfig | None = None) -> Any:
        """Start a background interaction; return its id."""
        if step.inputs:
            raise ProviderError(
                "GeminiOmniVideoProvider supports text-to-video only; image inputs "
                "are not supported yet.",
                error_code=ProviderErrorCode.INVALID_INPUT,
            )
        try:
            payload = self.prepare_payload(step)
            interactions = self._interactions()
            interaction = interactions.create(
                model=step.model,
                input=payload.get("prompt", step.prompt or ""),
                background=True,
                response_format=self._response_format(payload),
            )
            return interaction.id
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"Gemini Omni submit failed: {exc}",
                error_code=map_google_error(exc),
                retry_after=retry_after_from_response(exc),
            ) from exc

    def poll(self, prediction_id: Any, config: RunnableConfig | None = None) -> bool:
        """True once the interaction reaches a terminal status.

        The terminal result is cached for ``fetch_output``, which consumes it.
        """
        try:
            interaction = self._interactions().get(prediction_id)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"Gemini Omni poll failed: {exc}",
                error_code=map_google_error(exc),
                retry_after=retry_after_from_response(exc),
            ) from exc
        if interaction.status in _TERMINAL_STATUSES:
            self._cache_poll_result(prediction_id, interaction)
            return True
        return False

    def fetch_output(self, prediction_id: Any, step: Step) -> Step:
        """Download each generated video to a local ``file://`` asset."""
        try:
            interaction = self._get_cached_poll_result(prediction_id)
            if interaction is None:
                interaction = self._interactions().get(prediction_id)
            step.provider_payload = {
                "google": {"interaction_id": prediction_id, "model": step.model}
            }
            if interaction.status != "completed":
                raise ProviderError(
                    f"Gemini Omni interaction {prediction_id} ended with status "
                    f"{interaction.status!r}",
                    error_code=ProviderErrorCode.UNKNOWN,
                )

            client = self._get_client()
            has_audio = bool(self._models.get(step.model).extras.get("has_audio"))
            videos = _interaction_videos(interaction)
            # Download everything before writing anything, and write all-or-nothing,
            # so a retried fetch after a transient failure starts clean.
            blobs: list[bytes] = []
            for video in videos:
                if getattr(video, "data", None):
                    data = base64.b64decode(video.data)
                elif getattr(video, "uri", None):
                    # Byte-returning form; ``destination=`` needs google-genai>=2.21.
                    data = client.files.download(file=video.uri)
                else:
                    raise ProviderError("Gemini Omni video output has neither data nor uri")
                if not data:
                    raise ProviderError("Gemini Omni video download returned no bytes")
                blobs.append(data)
            if not blobs:
                raise ProviderError(
                    f"Gemini Omni interaction {prediction_id} completed with no video output"
                )
            urls = persist_videos(step, blobs, self._output_dir)
            step.assets.extend(video_asset(url, step, has_audio) for url in urls)

            self._apply_registry_pricing(step)
            return step
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"Gemini Omni fetch_output failed: {exc}",
                error_code=map_google_error(exc),
                retry_after=retry_after_from_response(exc),
            ) from exc
