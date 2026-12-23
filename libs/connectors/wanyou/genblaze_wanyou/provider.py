"""WanYou (lxmone.xyz) image and video generation provider.

WanYou exposes OpenAI-compatible image endpoints (``POST /v1/images/generations``
and ``POST /v1/images/edits``), asynchronous video generation endpoints
(``POST /v1/videos`` and ``POST /v1/videos/generations`` with
``GET /v1/videos/{id}`` polling and ``GET /v1/videos/{id}/content`` download),
and a public live model catalog at ``GET /api/v1/docs/model-catalog``.

The connector deliberately never retries POST submission automatically because
a transport failure after submission is ambiguous and replaying a POST could
create a duplicate billable generation.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any
from urllib.parse import quote

import httpx
from genblaze_core.exceptions import ProviderError
from genblaze_core.models.asset import Asset, VideoMetadata
from genblaze_core.models.enums import Modality, ProviderErrorCode
from genblaze_core.models.step import Step
from genblaze_core.providers import (
    BaseProvider,
    DiscoverySupport,
    ModelFamily,
    ModelRegistry,
    ModelSpec,
    ProviderCapabilities,
    RetryPolicy,
    validate_asset_url,
    validate_chain_input_url,
)
from genblaze_core.providers.retry import retry_after_from_response
from genblaze_core.runnable.config import RunnableConfig

from ._errors import map_wanyou_error

_DEFAULT_BASE_URL = "https://lxmone.xyz"
_CATALOG_PATH = "/api/v1/docs/model-catalog"
_TERMINAL_STATUSES = frozenset(
    {"completed", "succeeded", "done", "failed", "expired", "cancelled", "canceled"}
)
_FAILED_STATUSES = frozenset({"failed", "expired", "cancelled", "canceled"})
_URL_PARAM_KEYS = frozenset(
    {
        "image",
        "image_url",
        "images",
        "first_frame",
        "last_frame",
        "input_reference",
        "reference_images",
        "reference_videos",
        "reference_audios",
        "video",
        "video_url",
        "audio",
        "audio_url",
    }
)
_PROTOCOL_B_RE = re.compile(r"(?:-hc$|^minimax-h3-[bc]$)", re.IGNORECASE)

_WANYOU_VIDEO_FAMILY = ModelFamily(
    name="wanyou-video",
    pattern=re.compile(
        r"^(?:seedance|kling|wan3\.0|minimax-h3|grok-imagine-video|pixverse-v7|happywan|gemini-omni)"
    ),
    spec_template=ModelSpec(model_id="*", modality=Modality.VIDEO),
    description="WanYou async video models via /v1/videos and /v1/videos/generations.",
    example_slugs=(
        "seedance-2.5-flash",
        "seedance-2.0",
        "kling-4.0-flash",
        "kling-4.5-preview",
        "wan3.0-video",
        "minimax-h3-8s",
        "grok-imagine-video-1.5",
        "pixverse-v7",
    ),
)

_WANYOU_IMAGE_FAMILY = ModelFamily(
    name="wanyou-image",
    pattern=re.compile(r"^(?:gpt-image|seedream|nano-banana|grok-imagine-image|Midjourney-v8)"),
    spec_template=ModelSpec(model_id="*", modality=Modality.IMAGE),
    description="WanYou OpenAI-compatible image generation and multi-image editing models.",
    example_slugs=(
        "gpt-image-2.6-flare",
        "gpt-image-2.6-sunburst",
        "seedream-5.5",
        "nano-banana-3",
    ),
)


def _video_submit_path(model: str) -> str:
    if _PROTOCOL_B_RE.search(model.strip()):
        return "/v1/videos/generations"
    return "/v1/videos"


def _validate_url_params(params: dict[str, Any]) -> None:
    for key in _URL_PARAM_KEYS:
        value = params.get(key)
        values = value if isinstance(value, list) else [value]
        for item in values:
            if isinstance(item, dict):
                item = item.get("url")
            if isinstance(item, str) and item:
                validate_chain_input_url(item)


def _extract_video_url(data: dict[str, Any]) -> str | None:
    for key in ("video_url", "url"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    video = data.get("video")
    if isinstance(video, dict) and isinstance(video.get("url"), str) and video["url"].strip():
        return video["url"].strip()
    metadata = data.get("metadata")
    if (
        isinstance(metadata, dict)
        and isinstance(metadata.get("direct_url"), str)
        and metadata["direct_url"].strip()
    ):
        return metadata["direct_url"].strip()
    nested = data.get("data")
    if isinstance(nested, dict):
        for key in ("video_url", "url"):
            val = nested.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


class WanYouProvider(BaseProvider):
    """Opt-in WanYou (lxmone.xyz) adapter for image and video generation.

    Args:
        api_key: WanYou API key. Defaults to ``WANYOU_API_KEY``.
        base_url: API origin. Defaults to ``https://lxmone.xyz``.
        poll_interval: Initial seconds between video status polls.
        poll_get_retries: Bounded retries for transient status GET failures.
        http_timeout: Per-request HTTP timeout in seconds.
        http_client: Optional injected client, primarily for tests.
        models: Optional custom model registry.
        retry_policy: Optional core retry policy. The default has one attempt so
            the core never repeats a potentially billable POST submission.
    """

    name = "wanyou"
    discovery_support = DiscoverySupport.NATIVE

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = _DEFAULT_BASE_URL,
        poll_interval: float = 10.0,
        poll_get_retries: int = 2,
        http_timeout: float = 120.0,
        http_client: httpx.Client | None = None,
        models: ModelRegistry | None = None,
        retry_policy: RetryPolicy | None = None,
        probe_cache_ttl: float | None = None,
        probe_cache_max_entries: int | None = None,
    ) -> None:
        if poll_get_retries < 0:
            raise ValueError("poll_get_retries must be >= 0")
        super().__init__(
            models=models,
            retry_policy=retry_policy or RetryPolicy(max_attempts=1),
            probe_cache_ttl=probe_cache_ttl,
            probe_cache_max_entries=probe_cache_max_entries,
        )
        self.poll_interval = poll_interval
        self.poll_get_retries = poll_get_retries
        self._api_key = api_key if api_key is not None else os.getenv("WANYOU_API_KEY")
        self._base_url = base_url.rstrip("/")
        if self._base_url.endswith("/v1"):
            self._base_url = self._base_url[:-3]
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=http_timeout)

    @classmethod
    def create_registry(cls) -> ModelRegistry:
        return ModelRegistry(
            provider_families=(_WANYOU_VIDEO_FAMILY, _WANYOU_IMAGE_FAMILY),
            fallback=ModelSpec(model_id="*", modality=Modality.VIDEO),
        )

    def close(self) -> None:
        """Release the connection pool of an internally created ``httpx.Client``.

        No-op for an injected ``http_client``: the caller owns its lifecycle.
        Idempotent.
        """
        if self._owns_client:
            self._client.close()

    def _fetch_models(self) -> list[str]:
        """Fetch live available image and video model IDs from the public catalog."""
        response = self._client.get(f"{self._base_url}{_CATALOG_PATH}")
        response.raise_for_status()
        payload = response.json()
        models = payload.get("data", {}).get("models", []) if isinstance(payload, dict) else []
        return [
            entry["name"]
            for entry in models
            if isinstance(entry, dict)
            and entry.get("available") is True
            and entry.get("purpose") in ("image", "video")
            and isinstance(entry.get("name"), str)
        ]

    def get_capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supported_modalities=[Modality.IMAGE, Modality.VIDEO],
            supported_inputs=["text", "image", "video", "audio"],
            accepts_chain_input=True,
            models=self._models.known(),
            output_formats=["image/png", "image/jpeg", "video/mp4"],
        )

    def normalize_params(
        self, params: dict[str, Any], modality: Modality | None = None
    ) -> dict[str, Any]:
        normalized = dict(params)
        if modality == Modality.VIDEO and "seconds" in normalized and "duration" not in normalized:
            normalized["duration"] = normalized.pop("seconds")
        return normalized

    def _headers(self) -> dict[str, str]:
        if not self._api_key:
            raise ProviderError(
                "WanYou API key is required. Set WANYOU_API_KEY or pass api_key.",
                error_code=ProviderErrorCode.AUTH_FAILURE,
            )
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

    def _submit_image(self, step: Step, params: dict[str, Any]) -> str:
        chain_urls = [inp.url for inp in step.inputs]
        existing = params.get("images")
        images: list[Any] = []
        if isinstance(existing, list):
            images.extend(existing)
        elif isinstance(existing, str) and existing:
            images.append(existing)
        images.extend(chain_urls)

        payload: dict[str, Any] = {
            **params,
            "model": step.model,
            "prompt": step.prompt or "",
        }
        payload.setdefault("response_format", "url")
        if images:
            payload["images"] = images
            endpoint = "/v1/images/edits"
        else:
            endpoint = "/v1/images/generations"

        response = self._client.post(
            f"{self._base_url}{endpoint}",
            headers=self._headers(),
            json=payload,
        )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or not isinstance(body.get("data"), list):
            raise ValueError("WanYou image response did not include a data list")
        urls = [
            item["url"]
            for item in body["data"]
            if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"].strip()
        ]
        if not urls:
            raise ProviderError(
                "WanYou image generation completed without output URLs",
                error_code=ProviderErrorCode.MODEL_ERROR,
            )
        prediction_id = f"img:{step.step_id}"
        self._cache_poll_result(
            prediction_id,
            {"_sync_image": True, "status": "completed", "urls": urls},
        )
        return prediction_id

    def _submit_video(self, step: Step, params: dict[str, Any]) -> str:
        chain_urls = [inp.url for inp in step.inputs]
        if chain_urls:
            existing_refs = params.get("reference_images")
            refs: list[Any] = []
            if isinstance(existing_refs, list):
                refs.extend(existing_refs)
            elif isinstance(existing_refs, str) and existing_refs:
                refs.append(existing_refs)
            refs.extend(chain_urls)
            params["reference_images"] = refs

        endpoint = _video_submit_path(step.model)
        payload = {**params, "model": step.model, "prompt": step.prompt or ""}
        response = self._client.post(
            f"{self._base_url}{endpoint}",
            headers=self._headers(),
            json=payload,
        )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("WanYou returned a non-object video submit response")
        nested = body.get("data")
        data: dict[str, Any] = nested if isinstance(nested, dict) else body
        task_id = data.get("id") or data.get("task_id") or data.get("request_id")
        if not task_id:
            raise ValueError("WanYou submit response did not include a task id")
        return str(task_id)

    def submit(self, step: Step, config: RunnableConfig | None = None) -> Any:
        """Submit exactly one generation request; this method never retries."""
        if step.inputs:
            for inp in step.inputs:
                validate_chain_input_url(inp.url)
        params = self.normalize_params(dict(step.params), step.modality)
        _validate_url_params(params)
        try:
            if step.modality == Modality.IMAGE:
                return self._submit_image(step, params)
            if step.modality == Modality.VIDEO:
                return self._submit_video(step, params)
            raise ProviderError(
                "WanYou generation requires modality=Modality.IMAGE or Modality.VIDEO",
                error_code=ProviderErrorCode.INVALID_INPUT,
            )
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"WanYou submit failed: {exc}",
                error_code=map_wanyou_error(exc),
                retry_after=retry_after_from_response(exc),
            ) from exc

    def _get_video_task(self, prediction_id: Any) -> dict[str, Any]:
        last_error: Exception | None = None
        encoded = quote(str(prediction_id), safe="")
        for attempt in range(self.poll_get_retries + 1):
            try:
                response = self._client.get(
                    f"{self._base_url}/v1/videos/{encoded}",
                    headers=self._headers(),
                )
                response.raise_for_status()
                body = response.json()
                if not isinstance(body, dict):
                    raise ValueError("WanYou returned a non-object poll response")
                return body
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                last_error = exc
                if attempt == self.poll_get_retries:
                    break
                time.sleep(min(0.25 * (2**attempt), 1.0))
        assert last_error is not None
        raise last_error

    def poll(self, prediction_id: Any, config: RunnableConfig | None = None) -> bool:
        if str(prediction_id).startswith("img:"):
            return True
        try:
            data = self._get_video_task(prediction_id)
            nested = data.get("data")
            raw_status = data.get("status") or (
                nested.get("status") if isinstance(nested, dict) else ""
            )
            status = str(raw_status).lower()
            if status == "unverified":
                raise ProviderError(
                    f"WanYou task {prediction_id} is unverified; "
                    "retain task ID and do not resubmit",
                    error_code=ProviderErrorCode.UNKNOWN,
                )
            if status in _TERMINAL_STATUSES:
                self._cache_poll_result(prediction_id, data)
                return True
            return False
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"WanYou poll failed: {exc}",
                error_code=map_wanyou_error(exc),
                retry_after=retry_after_from_response(exc),
            ) from exc

    def fetch_output(self, prediction_id: Any, step: Step) -> Step:
        try:
            data = self._get_cached_poll_result(prediction_id)
            if data is None:
                if str(prediction_id).startswith("img:"):
                    raise ProviderError(
                        "WanYou cached image result is no longer available",
                        error_code=ProviderErrorCode.UNKNOWN,
                    )
                data = self._get_video_task(prediction_id)

            if data.get("_sync_image"):
                for url in data.get("urls", []):
                    validate_asset_url(url)
                    step.assets.append(Asset(url=url, media_type="image/png"))
                step.provider_payload = {
                    "wanyou": {"task_id": str(prediction_id), "status": "completed"}
                }
                return step

            nested = data.get("data")
            raw_status = data.get("status") or (
                nested.get("status") if isinstance(nested, dict) else ""
            )
            status = str(raw_status).lower()
            if status in _FAILED_STATUSES:
                err = data.get("error")
                message = (
                    err.get("message")
                    if isinstance(err, dict) and err.get("message")
                    else err or data.get("message") or status
                )
                raise ProviderError(
                    f"WanYou generation failed: {message}",
                    error_code=ProviderErrorCode.MODEL_ERROR,
                )

            video_url = _extract_video_url(data)
            if not video_url:
                encoded = quote(str(prediction_id), safe="")
                video_url = f"{self._base_url}/v1/videos/{encoded}/content"

            validate_asset_url(video_url)
            step.assets.append(
                Asset(
                    url=video_url,
                    media_type="video/mp4",
                    video=VideoMetadata(codec="h264"),
                )
            )
            step.provider_payload = {
                "wanyou": {
                    "task_id": str(prediction_id),
                    "status": status,
                }
            }
            return step
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"WanYou output fetch failed: {exc}",
                error_code=map_wanyou_error(exc),
            ) from exc
