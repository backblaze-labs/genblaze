"""Catalog-decoupling tests for genblaze-google 0.3.0.

Coverage:

* ``DiscoverySupport.PARTIAL`` declared on Veo + Imagen.
* Family-pattern resolution, with cross-modality isolation (Veo
  doesn't match imagen-/gemini- slugs and vice-versa).
* ``client.models.get`` family probe maps 200 → LIVE, 404 → DEAD,
  other errors → UNKNOWN.
* ``validate_model`` outcomes: OK_AUTHORITATIVE for live, NOT_FOUND
  for dead, OK_PROVISIONAL when probe inconclusive.
* Pricing-removed contract: registry default specs carry no pricing.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from genblaze_core.providers import (
    DiscoverySupport,
    LiveProbeResult,
    ValidationOutcome,
    ValidationSource,
)

# Legacy providers warn at construction; asserted in their own test modules.
pytestmark = [
    pytest.mark.filterwarnings("ignore:Google shut down Veo on the Gemini API:FutureWarning"),
    pytest.mark.filterwarnings("ignore:Google shut down every Imagen model:FutureWarning"),
]


@pytest.fixture(autouse=True)
def _patch_google_sdk():
    """Avoid importing the real google-genai package in tests."""
    mock_types = MagicMock()
    mock_genai = MagicMock()
    mock_google_mod = MagicMock()
    mock_google_mod.genai = mock_genai
    with patch.dict(
        "sys.modules",
        {
            "google": mock_google_mod,
            "google.genai": mock_genai,
            "google.genai.types": mock_types,
        },
    ):
        yield


# --- DiscoverySupport declarations ---------------------------------------


class TestDiscoverySupportDeclarations:
    def test_veo_partial(self) -> None:
        from genblaze_google import VeoProvider

        assert VeoProvider.discovery_support is DiscoverySupport.PARTIAL

    def test_imagen_partial(self) -> None:
        from genblaze_google import ImagenProvider

        assert ImagenProvider.discovery_support is DiscoverySupport.PARTIAL


# --- Family resolution + cross-modality isolation ------------------------


class TestVeoFamily:
    def test_legacy_veo_2_routes_to_legacy_family(self) -> None:
        """veo-2.x slugs match ``google-veo-legacy`` (no audio).

        Includes the bare ``veo-2`` form to pin the trailing ``|$``
        anchor on the pattern — without it, the bare slug would fall
        through to the modern catch-all and incorrectly inherit
        ``has_audio=True``.
        """
        from genblaze_google import VeoProvider

        provider = VeoProvider(api_key="test")
        for slug in ("veo-2", "veo-2.0-generate-001", "veo-2-pro", "veo-2.5-pro"):
            match = provider._models.match_family(slug)
            assert match is not None, slug
            assert match.family.name == "google-veo-legacy", slug
            # Legacy never carries has_audio.
            assert "has_audio" not in match.spec.extras, slug

    def test_modern_veo_3plus_routes_to_modern_family(self) -> None:
        """veo-3.x and beyond match ``google-veo`` (catch-all with audio)."""
        from genblaze_google import VeoProvider

        provider = VeoProvider(api_key="test")
        for slug in (
            "veo-3.0-generate-001",
            "veo-3.0-fast-generate-001",
        ):
            match = provider._models.match_family(slug)
            assert match is not None, slug
            assert match.family.name == "google-veo", slug

    def test_legacy_family_lacks_has_audio(self) -> None:
        """B3 invariant: Veo 2 spec_template carries no ``has_audio`` flag,
        so the provider populates ``VideoMetadata.has_audio=False``."""
        from genblaze_google import VeoProvider

        provider = VeoProvider(api_key="test")
        spec = provider._models.get("veo-2.0-generate-001")
        assert "has_audio" not in spec.extras
        # Provider's bool() coercion produces False for missing key.
        assert bool(spec.extras.get("has_audio")) is False

    def test_modern_family_carries_has_audio(self) -> None:
        """B3 invariant: every veo-3+ slug inherits ``extras['has_audio']=True``
        from the modern family — replaces the legacy ``startswith('veo-3')`` check."""
        from genblaze_google import VeoProvider

        provider = VeoProvider(api_key="test")
        for slug in (
            "veo-3.0-generate-001",
            "veo-3.0-fast-generate-001",
        ):
            spec = provider._models.get(slug)
            assert spec.extras.get("has_audio") is True, slug

    def test_future_variants_inherit_audio_via_modern_family(self) -> None:
        """Future ``veo-N`` slugs (N>=3) match the modern catch-all and
        inherit ``has_audio=True`` automatically — no provider release
        required when Google ships a new major version."""
        from genblaze_google import VeoProvider

        provider = VeoProvider(api_key="test")
        for slug in (
            "veo-4.0-generate-001",
            "veo-3.0-ultra-generate-002",
            "veo-9-experimental",
        ):
            match = provider._models.match_family(slug)
            assert match is not None, slug
            assert match.family.name == "google-veo", slug
            assert match.spec.extras.get("has_audio") is True, slug

    def test_family_ordering_legacy_first(self) -> None:
        """B3 invariant: ``provider_families`` lists legacy BEFORE modern
        so first-match-wins routes veo-2.* correctly. If the catch-all
        ``^veo-`` came first, veo-2.0 would silently get ``has_audio=True``."""
        from genblaze_google import VeoProvider

        provider = VeoProvider(api_key="test")
        family_names = [f.name for f in provider._models.families]
        legacy_idx = family_names.index("google-veo-legacy")
        modern_idx = family_names.index("google-veo")
        assert legacy_idx < modern_idx, (
            f"google-veo-legacy must come before google-veo in resolution order; "
            f"got {family_names}"
        )

    def test_imagen_and_gemini_slugs_dont_match(self) -> None:
        from genblaze_google import VeoProvider

        provider = VeoProvider(api_key="test")
        for slug in ("imagen-3.0-generate-002", "gemini-2.5-flash"):
            assert provider._models.match_family(slug) is None, slug


class TestImagenFamily:
    def test_current_models_match(self) -> None:
        from genblaze_google import ImagenProvider

        provider = ImagenProvider(api_key="test")
        for slug in ("imagen-3.0-generate-002", "imagen-3.0-fast-generate-001"):
            match = provider._models.match_family(slug)
            assert match is not None and match.family.name == "google-imagen", slug

    def test_future_variants_inherit(self) -> None:
        from genblaze_google import ImagenProvider

        provider = ImagenProvider(api_key="test")
        for slug in ("imagen-4.0-generate-001", "imagen-3.0-ultra-001"):
            assert provider._models.match_family(slug) is not None, slug

    def test_veo_and_gemini_slugs_dont_match(self) -> None:
        from genblaze_google import ImagenProvider

        provider = ImagenProvider(api_key="test")
        for slug in ("veo-2.0-generate-001", "gemini-2.5-flash"):
            assert provider._models.match_family(slug) is None, slug


class TestGeminiImageFamily:
    def test_examples_lead_with_google_recommended_model(self) -> None:
        """Google recommends Nano Banana 2.1 for new projects."""
        from genblaze_google._families import GOOGLE_GEMINI_IMAGE_FAMILY

        assert GOOGLE_GEMINI_IMAGE_FAMILY.example_slugs[0] == "gemini-nano-banana-2.1"


class TestVeoExampleSlugs:
    def test_only_vertex_ga_veo_slugs_are_advertised(self) -> None:
        """Veo 2.0/3.0 and the 3.1 previews are shut down; Vertex GA 3.1 is
        the only live Veo surface."""
        from genblaze_google._families import GOOGLE_VEO_FAMILY, GOOGLE_VEO_LEGACY_FAMILY

        assert GOOGLE_VEO_FAMILY.example_slugs == (
            "veo-3.1-generate-001",
            "veo-3.1-fast-generate-001",
        )
        assert GOOGLE_VEO_LEGACY_FAMILY.example_slugs == ()


# --- Family probe (client.models.get) ------------------------------------


class TestProbeMapping:
    def test_returns_live_when_get_succeeds(self) -> None:
        from genblaze_google._probe import google_models_get_probe

        client = MagicMock()
        client.models.get.return_value = MagicMock(name="veo-3.0-generate-001")
        assert (
            google_models_get_probe("veo-3.0-generate-001", client=client) is LiveProbeResult.LIVE
        )
        client.models.get.assert_called_once_with(model="veo-3.0-generate-001")

    def test_returns_dead_on_404_status_attr(self) -> None:
        from genblaze_google._probe import google_models_get_probe

        client = MagicMock()
        err = Exception("model not found")
        err.status_code = 404
        client.models.get.side_effect = err
        assert google_models_get_probe("dead-slug", client=client) is LiveProbeResult.DEAD

    def test_returns_dead_on_404_in_message(self) -> None:
        from genblaze_google._probe import google_models_get_probe

        client = MagicMock()
        client.models.get.side_effect = Exception("404 NOT_FOUND: model not available")
        assert google_models_get_probe("dead-slug", client=client) is LiveProbeResult.DEAD

    def test_returns_unknown_on_403(self) -> None:
        from genblaze_google._probe import google_models_get_probe

        client = MagicMock()
        err = Exception("permission denied")
        err.status_code = 403
        client.models.get.side_effect = err
        assert google_models_get_probe("locked-slug", client=client) is LiveProbeResult.UNKNOWN

    def test_returns_unknown_on_transport_error(self) -> None:
        from genblaze_google._probe import google_models_get_probe

        client = MagicMock()
        client.models.get.side_effect = ConnectionError("dns failure")
        assert google_models_get_probe("any", client=client) is LiveProbeResult.UNKNOWN


# --- validate_model outcomes ---------------------------------------------


class TestValidateModelVeo:
    def test_authoritative_when_probe_live(self) -> None:
        from genblaze_google import VeoProvider

        provider = VeoProvider(api_key="test")
        client = MagicMock()
        client.models.get.return_value = MagicMock()
        provider._client = client

        result = provider.validate_model("veo-3.0-generate-001")
        assert result.outcome is ValidationOutcome.OK_AUTHORITATIVE
        assert result.source is ValidationSource.PROBE

    def test_not_found_when_probe_dead(self) -> None:
        from genblaze_google import VeoProvider

        provider = VeoProvider(api_key="test")
        client = MagicMock()
        err = Exception("404 not found")
        err.status_code = 404
        client.models.get.side_effect = err
        provider._client = client

        result = provider.validate_model("veo-9.9-ghost")
        assert result.outcome is ValidationOutcome.NOT_FOUND

    def test_provisional_when_probe_unknown(self) -> None:
        from genblaze_google import VeoProvider

        provider = VeoProvider(api_key="test")
        client = MagicMock()
        client.models.get.side_effect = ConnectionError("network down")
        provider._client = client

        result = provider.validate_model("veo-3.0-generate-001")
        assert result.outcome is ValidationOutcome.OK_PROVISIONAL


class TestValidateModelImagen:
    def test_authoritative_when_probe_live(self) -> None:
        from genblaze_google import ImagenProvider

        provider = ImagenProvider(api_key="test")
        client = MagicMock()
        client.models.get.return_value = MagicMock()
        provider._client = client

        result = provider.validate_model("imagen-3.0-generate-002")
        assert result.outcome is ValidationOutcome.OK_AUTHORITATIVE
        assert result.source is ValidationSource.PROBE


# --- Pricing-removed contract --------------------------------------------


class TestPricingPhaseOut:
    def test_veo_default_spec_no_pricing(self) -> None:
        from genblaze_google import VeoProvider

        provider = VeoProvider(api_key="test")
        for slug in (
            "veo-2.0-generate-001",
            "veo-3.0-generate-001",
            "veo-3.0-fast-generate-001",
        ):
            assert provider._models.get(slug).pricing is None, slug

    def test_imagen_default_spec_no_pricing(self) -> None:
        from genblaze_google import ImagenProvider

        provider = ImagenProvider(api_key="test")
        for slug in ("imagen-3.0-generate-002", "imagen-3.0-fast-generate-001"):
            assert provider._models.get(slug).pricing is None, slug


# --- Doc-drift guard (#233) -----------------------------------------------
#
# The probe tests above mock ``models.get`` to succeed, so a doc or example
# still naming a shut-down slug would grade OK_AUTHORITATIVE in CI while
# being DEAD against the real API. These guard the example scripts and the
# README quickstarts against that drift.
#
# Scoped to the named provider's ``.step`` call specifically (not "any live
# slug anywhere in the file") so a live slug elsewhere in the file can't
# mask a dead one in the actual call.


def _extract_step_model_slug(source: str, provider_class: str) -> str | None:
    """Return the ``model=`` kwarg of the first ``.step(<provider>, ...)``
    call in ``source`` whose provider is ``provider_class``, or ``None``.

    Handles an inline ``.step(Provider(...), model=...)`` (as in the README)
    and a variable bound to ``Provider(...)`` earlier and passed by name (as
    in the example scripts).
    """
    import ast

    tree = ast.parse(source)

    def _is_provider_call(node: ast.expr) -> bool:
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == provider_class
        )

    bound_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_provider_call(node.value):
            bound_names.update(t.id for t in node.targets if isinstance(t, ast.Name))

    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "step"
            and node.args
        ):
            continue
        arg = node.args[0]
        if not (_is_provider_call(arg) or (isinstance(arg, ast.Name) and arg.id in bound_names)):
            continue
        for kw in node.keywords:
            if kw.arg == "model" and isinstance(kw.value, ast.Constant):
                return kw.value.value
    return None


def _readme_quickstart(heading_prefix: str) -> str:
    import pathlib
    import re

    readme = (pathlib.Path(__file__).resolve().parents[1] / "README.md").read_text()
    # First ```python block under the heading, skipping other fenced blocks
    # (e.g. a ```bash env setup) but never crossing into the next section.
    match = re.search(
        rf"## Quickstart — {re.escape(heading_prefix)}[^\n]*\n(?:(?!\n## ).)*?```python\n(.*?)```",
        readme,
        re.DOTALL,
    )
    assert match, f"no '{heading_prefix}' quickstart code block in the google README"
    return match.group(1)


def _example_source(name: str) -> str:
    import pathlib

    return (pathlib.Path(__file__).resolve().parents[4] / "examples" / name).read_text()


_LIVE_SLUG_CASES = [
    ("example", "gemini_image_pipeline.py", "GeminiImageProvider", "GOOGLE_GEMINI_IMAGE_FAMILY"),
    ("readme", "Gemini-native", "GeminiImageProvider", "GOOGLE_GEMINI_IMAGE_FAMILY"),
    ("example", "veo_video_pipeline.py", "VeoProvider", "GOOGLE_VEO_FAMILY"),
    ("readme", "Veo", "VeoProvider", "GOOGLE_VEO_FAMILY"),
]


@pytest.mark.parametrize(("kind", "where", "provider_class", "family_name"), _LIVE_SLUG_CASES)
def test_docs_use_live_slugs(kind: str, where: str, provider_class: str, family_name: str) -> None:
    from genblaze_google import _families

    family = getattr(_families, family_name)
    source = _example_source(where) if kind == "example" else _readme_quickstart(where)
    slug = _extract_step_model_slug(source, provider_class)

    assert slug is not None, f"no {provider_class} .step(model=...) call in {kind} {where!r}"
    assert slug in family.example_slugs, (
        f"{kind} {where!r} passes model={slug!r} to {provider_class}, which is not a "
        f"live slug ({family.example_slugs}). See issue #233."
    )


def test_examples_no_longer_call_imagen() -> None:
    """Imagen is shut down, so no example script should construct it."""
    import pathlib

    examples = pathlib.Path(__file__).resolve().parents[4] / "examples"
    offenders = [p.name for p in examples.glob("*.py") if "ImagenProvider(" in p.read_text()]
    assert offenders == []


def test_veo_example_exits_cleanly_without_project(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing GOOGLE_CLOUD_PROJECT must exit with a setup hint, not a bare
    KeyError traceback."""
    import pathlib
    import runpy

    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    script = pathlib.Path(__file__).resolve().parents[4] / "examples" / "veo_video_pipeline.py"
    with pytest.raises(SystemExit) as excinfo:
        runpy.run_path(str(script), run_name="__main__")
    assert "GOOGLE_CLOUD_PROJECT" in str(excinfo.value.code)
