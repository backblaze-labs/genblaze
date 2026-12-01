"""ImagenProvider — adapter for Google Imagen image generation.

.. deprecated::
    Google shut down every Imagen model on 2026-08-17, on both the Gemini
    API and Vertex AI. Constructing the provider emits a ``FutureWarning``;
    use ``GeminiImageProvider`` (e.g. ``gemini-nano-banana-2.1``). The class
    will be removed in the next minor release.

Synchronous API: client.models.generate_images() returns images directly.

**Catalog architecture (genblaze-core 0.3.0):** the SDK ships the
pattern-keyed ``google-imagen`` family (``^imagen-``) instead of a
hardcoded slug list. Liveness comes from ``google_models_get_probe``
(``client.models.get(model=slug)``), so dead slugs surface at preflight
rather than mid-call. Every Imagen slug is shut down upstream; see the
deprecation note above.

Docs: https://ai.google.dev/gemini-api/docs/image-generation
"""

from __future__ import annotations

import warnings
from dataclasses import replace
from pathlib import Path
from typing import Any

from genblaze_core._utils import local_file_url
from genblaze_core.exceptions import ProviderError
from genblaze_core.models.asset import Asset
from genblaze_core.models.enums import Modality, ProviderErrorCode
from genblaze_core.models.step import Step
from genblaze_core.providers import (
    DiscoverySupport,
    ModelRegistry,
    ModelSpec,
    ProviderCapabilities,
    RetryPolicy,
    SyncProvider,
    ValidationOutcome,
    ValidationResult,
    ValidationSource,
    get_output_path,
)
from genblaze_core.providers.retry import retry_after_from_response
from genblaze_core.runnable.config import RunnableConfig

from genblaze_google._client import GoogleClientMixin
from genblaze_google._errors import map_google_error
from genblaze_google._families import GOOGLE_IMAGEN_FAMILY

_FALLBACK = ModelSpec(model_id="*", modality=Modality.IMAGE)


class ImagenProvider(GoogleClientMixin, SyncProvider):
    """Provider adapter for Google Imagen image generation.

    Models match the ``google-imagen`` family (``^imagen-``). Google shut
    them all down on 2026-08-17; use ``GeminiImageProvider`` instead.

    Imagen returns image bytes directly (synchronous, not operation-based).
    Output is saved to files; use ObjectStorageSink for cloud upload.

    Args:
        api_key: Gemini API key. Falls back to GEMINI_API_KEY env var.
        project: GCP project ID for Vertex AI auth.
        location: GCP region for Vertex AI (default "us-central1").
        output_dir: Directory for output image files (default system temp).
        models: Optional custom ``ModelRegistry`` — overrides the class default.
        retry_policy: Optional retry policy override.
        probe_cache_ttl: Per-instance probe-cache TTL.
        probe_cache_max_entries: Per-instance probe-cache size cap.
    """

    name = "google-imagen"
    discovery_support = DiscoverySupport.PARTIAL
    """google-genai exposes ``client.models.get`` per-slug; that's
    authoritative for catalog membership (not account entitlement —
    see ``validate_model``). There's no Imagen-only catalog listing
    endpoint, so we stay PARTIAL and rely on the family probe."""

    @classmethod
    def create_registry(cls) -> ModelRegistry:
        return ModelRegistry(
            provider_families=(GOOGLE_IMAGEN_FAMILY,),
            fallback=_FALLBACK,
        )

    def get_capabilities(self) -> ProviderCapabilities:
        """Imagen: image generation from text prompts."""
        return ProviderCapabilities(
            supported_modalities=[Modality.IMAGE],
            supported_inputs=["text"],
            models=self._models.known(),
            output_formats=["image/png", "image/jpeg"],
        )

    def __init__(
        self,
        api_key: str | None = None,
        *,
        project: str | None = None,
        location: str = "us-central1",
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
        self._api_key = api_key
        self._project = project
        self._location = location
        self._output_dir = Path(output_dir) if output_dir else None
        self._client: Any = None
        warnings.warn(
            "Google shut down every Imagen model on 2026-08-17 (Gemini API and "
            "Vertex AI), so ImagenProvider requests will fail. Use "
            "GeminiImageProvider with gemini-nano-banana-2.1 or "
            "gemini-3-pro-image. ImagenProvider will be removed in the next "
            "minor release.",
            FutureWarning,
            # 3, not 2: BaseProvider's metaclass __call__ adds a frame.
            stacklevel=3,
        )

    @staticmethod
    def _is_entitlement_gated(model_id: str) -> bool:
        """True for the known entitlement-gated slugs; see ``validate_model``."""
        return model_id.startswith("imagen-4.0")

    def validate_model(self, model_id: str, *, refresh: bool = False) -> ValidationResult:
        """Re-grade a probe-confirmed-LIVE result to ``OK_PROVISIONAL`` for
        entitlement-gated imagen slugs.

        Canonical explanation of the Imagen entitlement gate (#206); other
        sites in this package cross-reference it rather than restate it.

        ``imagen-4.0-*`` return 200 from ``models.get`` but 404 "no longer
        available to new users" on ``:predict`` for keys created after the
        imagen 3.0->4.0 migration. ``models.get`` only proves catalog
        membership, not account entitlement. Confirming entitlement
        at preflight would require a real (billable) ``:predict`` call, so
        rather than spend money probing — or hard-failing with ``DEAD`` on any
        404, which would lock out an entitled user on an unrelated error — the
        known-gated ``imagen-4.0-*`` slugs are surfaced as ``OK_PROVISIONAL``:
        a warn that the slug is known but not confirmed callable with this key
        (mirrors the gmicloud entitlement-gating fix, #193). Every other slug
        keeps the base behavior. See #206.
        """
        result = super().validate_model(model_id, refresh=refresh)
        if (
            result.outcome is ValidationOutcome.OK_AUTHORITATIVE
            and result.source is ValidationSource.PROBE
            and self._is_entitlement_gated(model_id)
        ):
            return replace(
                result,
                outcome=ValidationOutcome.OK_PROVISIONAL,
                detail=(
                    f"known slug ({model_id!r} exists in Google's catalog per "
                    "models.get) but NOT confirmed callable with this API key: "
                    "imagen-4.0-* require account entitlement that isn't visible "
                    "at preflight (models.get returns 200; :predict 404s 'no "
                    "longer available to new users' for keys created after the "
                    "imagen 3.0->4.0 migration). A real run may 404; if so, use "
                    "the Gemini-native image models (google-gemini-image), which "
                    "need no such entitlement. See #206."
                ),
            )
        return result

    def generate(self, step: Step, config: RunnableConfig | None = None) -> Step:
        """Generate image(s) via the Google Imagen API."""
        client = self._get_client()
        try:
            from google.genai import types

            # Run the registry pipeline — enforces aspect_ratio constraint with
            # the legacy error wording before we touch the SDK.
            payload = self.prepare_payload(step)

            config_kwargs: dict = {}
            if "number_of_images" in payload:
                config_kwargs["number_of_images"] = int(payload["number_of_images"])
            if "aspect_ratio" in payload:
                config_kwargs["aspect_ratio"] = payload["aspect_ratio"]
            if "person_generation" in payload:
                config_kwargs["person_generation"] = payload["person_generation"]
            if "safety_filter_level" in payload:
                config_kwargs["safety_filter_level"] = payload["safety_filter_level"]
            if "output_mime_type" in payload:
                config_kwargs["output_mime_type"] = payload["output_mime_type"]

            gen_config = types.GenerateImagesConfig(**config_kwargs) if config_kwargs else None

            kwargs: dict = {
                "model": step.model,
                "prompt": payload.get("prompt", step.prompt or ""),
            }
            if gen_config is not None:
                kwargs["config"] = gen_config

            response = client.models.generate_images(**kwargs)

            # Safety filter can return 0 images without raising an error
            if not response.generated_images:
                raise ProviderError(
                    "Imagen returned no images — prompt may have been blocked by safety filters",
                    error_code=ProviderErrorCode.INVALID_INPUT,
                )

            mime_type = step.params.get("output_mime_type", "image/png")
            suffix = ".jpeg" if "jpeg" in mime_type else ".png"

            for i, img in enumerate(response.generated_images):
                out_path = get_output_path(
                    f"{step.step_id}_{i}", suffix.lstrip("."), self._output_dir
                )

                img.image.save(str(out_path))
                file_url = local_file_url(out_path.resolve())
                step.assets.append(Asset(url=file_url, media_type=mime_type))

            self._apply_registry_pricing(step)
            return step
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(
                f"Imagen generation failed: {exc}",
                error_code=map_google_error(exc),
                retry_after=retry_after_from_response(exc),
            ) from exc
