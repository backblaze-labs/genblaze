"""Tests for GeminiOmniVideoProvider (mocked — no real API calls).

The fake client mirrors google-genai's Interactions API as of 1.66:
``interactions.create(background=True)`` returns an ``Interaction`` with an
``id`` and ``status``; ``interactions.get(id)`` polls it; finished video
arrives in ``outputs`` as ``{"type": "video", "uri" | "data", ...}``.
"""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import pytest
from genblaze_core.exceptions import ProviderError
from genblaze_core.models.asset import Asset
from genblaze_core.models.enums import ProviderErrorCode, StepStatus
from genblaze_core.models.step import Step
from genblaze_core.testing import ProviderComplianceTests

_FILE_URI = "https://generativelanguage.googleapis.com/v1beta/files/abc123"
_VIDEO_BYTES = b"fake-mp4-bytes"


def _interaction(status: str, outputs: list | None = None) -> SimpleNamespace:
    return SimpleNamespace(id="interaction-1", status=status, outputs=outputs)


def _video_output(*, uri: str | None = _FILE_URI, data: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(type="video", uri=uri, data=data, mime_type="video/mp4")


def _make_client() -> MagicMock:
    client = MagicMock()
    client.vertexai = False
    client.interactions.create.return_value = _interaction("in_progress")
    client.interactions.get.return_value = _interaction("completed", [_video_output()])
    client.files.download.return_value = _VIDEO_BYTES
    return client


@pytest.fixture(autouse=True)
def _patch_google_sdk():
    mock_genai = MagicMock()
    mock_google_mod = MagicMock()
    mock_google_mod.genai = mock_genai
    with patch.dict(
        "sys.modules",
        {"google": mock_google_mod, "google.genai": mock_genai, "google.genai.types": MagicMock()},
    ):
        yield


@pytest.fixture
def omni(tmp_path):
    from genblaze_google import GeminiOmniVideoProvider

    provider = GeminiOmniVideoProvider(api_key="test-key", output_dir=tmp_path)
    provider._client = _make_client()
    return provider, provider._client, tmp_path


def _step(**params) -> Step:
    return Step(
        provider="google-omni",
        model="gemini-omni-1.2-flash",
        prompt="a paper boat on a pond",
        params=params,
    )


# --- submit ---


def test_submit_starts_background_interaction_with_uri_delivery(omni):
    """Background mode gives a pollable id; URI delivery avoids the 4 MB
    inline cap on a 10 s clip."""
    provider, client, _ = omni
    assert provider.submit(_step()) == "interaction-1"
    kwargs = client.interactions.create.call_args.kwargs
    assert kwargs["model"] == "gemini-omni-1.2-flash"
    assert kwargs["input"] == "a paper boat on a pond"
    assert kwargs["background"] is True
    assert kwargs["response_format"] == {"type": "video", "delivery": "uri"}


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"duration": 8}, {"duration": "8s"}),
        ({"duration_seconds": "15"}, {"duration": "15s"}),
        ({"duration": "3s"}, {"duration": "3s"}),
        ({"duration": 8.0}, {"duration": "8s"}),
        ({"aspect_ratio": "9:16"}, {"aspect_ratio": "9:16"}),
        ({"resolution": "4k"}, {"resolution": "4k"}),
    ],
)
def test_submit_maps_video_params_into_response_format(omni, params, expected):
    provider, client, _ = omni
    provider.submit(_step(**params))
    response_format = client.interactions.create.call_args.kwargs["response_format"]
    assert response_format == {"type": "video", "delivery": "uri", **expected}


@pytest.mark.parametrize(
    ("params", "match"),
    [
        ({"duration": 2}, "duration"),
        ({"duration": 16}, "duration"),
        ({"duration": "ten"}, "duration"),
        ({"duration": 8.5}, "duration"),
        ({"duration": "\uff18"}, "duration"),
        ({"aspect_ratio": "1:1"}, "aspect_ratio"),
        ({"resolution": "480p"}, "resolution"),
    ],
)
def test_submit_rejects_invalid_params_before_network(omni, params, match):
    provider, client, _ = omni
    with pytest.raises(ProviderError, match=match) as exc_info:
        provider.submit(_step(**params))
    assert exc_info.value.error_code == ProviderErrorCode.INVALID_INPUT
    client.interactions.create.assert_not_called()


def test_submit_rejects_image_inputs_until_supported(omni):
    """Text-to-video only for now; an input image must not be silently
    dropped from the request."""
    provider, client, _ = omni
    step = _step()
    step.inputs = [Asset(url="https://example.com/frame.png", media_type="image/png")]
    with pytest.raises(ProviderError, match="text-to-video") as exc_info:
        provider.submit(step)
    assert exc_info.value.error_code == ProviderErrorCode.INVALID_INPUT
    client.interactions.create.assert_not_called()


def test_submit_rejects_vertex_client(omni):
    """Omni and the Files API download are Gemini-API-only; a client routed
    to Vertex (e.g. GOOGLE_GENAI_USE_VERTEXAI) fails with a clear error."""
    provider, client, _ = omni
    client.vertexai = True
    with pytest.raises(ProviderError, match="Gemini API"):
        provider.submit(_step())
    client.interactions.create.assert_not_called()


def test_submit_reports_sdk_without_interactions(omni):
    provider, client, _ = omni
    del client.interactions
    with pytest.raises(ProviderError, match=r"google-genai>=1\.55"):
        provider.submit(_step())


# --- poll ---


@pytest.mark.parametrize("status", ["in_progress", "queued", "idle", "requires_continuation"])
def test_poll_false_while_running(omni, status):
    """google-genai 3.x adds queued / idle / requires_continuation; none end the job."""
    provider, client, _ = omni
    client.interactions.get.return_value = _interaction(status)
    assert provider.poll("interaction-1") is False


@pytest.mark.parametrize(
    "status", ["completed", "failed", "cancelled", "incomplete", "budget_exceeded"]
)
def test_poll_true_on_terminal_status(omni, status):
    provider, client, _ = omni
    client.interactions.get.return_value = _interaction(status)
    assert provider.poll("interaction-1") is True
    client.interactions.get.assert_called_once_with("interaction-1")


# --- fetch_output ---


def test_fetch_output_downloads_uri_to_local_hashed_asset(omni):
    provider, client, tmp_path = omni
    step = provider.fetch_output("interaction-1", _step(resolution="720p"))

    client.files.download.assert_called_once_with(file=_FILE_URI)
    asset = step.assets[0]
    assert asset.media_type == "video/mp4"
    local = Path(urlparse(asset.url).path)
    assert local.parent == tmp_path
    assert local.read_bytes() == _VIDEO_BYTES
    assert asset.video is not None and asset.video.has_audio is True
    assert asset.video.resolution == "720p"
    assert step.provider_payload["google"]["interaction_id"] == "interaction-1"


def test_fetch_output_decodes_inline_data(omni):
    provider, client, tmp_path = omni
    encoded = base64.b64encode(_VIDEO_BYTES).decode()
    client.interactions.get.return_value = _interaction(
        "completed", [_video_output(uri=None, data=encoded)]
    )
    step = provider.fetch_output("interaction-1", _step())
    client.files.download.assert_not_called()
    assert Path(urlparse(step.assets[0].url).path).read_bytes() == _VIDEO_BYTES


def test_fetch_output_reuses_cached_poll_result(omni):
    provider, client, _ = omni
    provider.poll("interaction-1")
    provider.fetch_output("interaction-1", _step())
    assert client.interactions.get.call_count == 1


def test_fetch_output_reads_videos_from_steps(omni):
    """google-genai 3.x returns output under ``steps[].content`` (type
    ``model_output``) and leaves ``outputs`` unset."""
    provider, client, _ = omni
    client.interactions.get.return_value = SimpleNamespace(
        id="interaction-1",
        status="completed",
        outputs=None,
        steps=[
            SimpleNamespace(type="user_input", content=[_video_output()]),
            SimpleNamespace(type="thought", content=None),
            SimpleNamespace(
                type="model_output",
                content=[SimpleNamespace(type="text", text="done"), _video_output()],
            ),
        ],
    )
    assert len(provider.fetch_output("interaction-1", _step()).assets) == 1


def test_fetch_output_skips_non_video_outputs(omni):
    provider, client, _ = omni
    client.interactions.get.return_value = _interaction(
        "completed", [SimpleNamespace(type="text", text="done"), _video_output()]
    )
    assert len(provider.fetch_output("interaction-1", _step()).assets) == 1


@pytest.mark.parametrize(
    "status", ["failed", "cancelled", "incomplete", "requires_action", "budget_exceeded"]
)
def test_fetch_output_raises_on_unsuccessful_status(omni, status):
    provider, client, _ = omni
    client.interactions.get.return_value = _interaction(status)
    with pytest.raises(ProviderError, match=status):
        provider.fetch_output("interaction-1", _step())


def test_fetch_output_attaches_no_assets_when_a_later_video_fails(omni):
    """Assets attach only once every video is saved, so a retried fetch
    can't duplicate the ones that landed before the failure."""
    provider, client, _ = omni
    client.interactions.get.return_value = _interaction(
        "completed", [_video_output(), _video_output(uri=None)]
    )
    step = _step()
    with pytest.raises(ProviderError, match="neither data nor uri"):
        provider.fetch_output("interaction-1", step)
    assert step.assets == []


def test_fetch_output_retry_succeeds_after_a_transient_later_download_failure(omni):
    """A transient failure on video 1 must not leave video 0 on disk, where the
    retry's O_EXCL write would refuse it as a non-retryable INVALID_INPUT."""
    provider, client, tmp_path = omni
    client.interactions.get.return_value = _interaction(
        "completed", [_video_output(), _video_output()]
    )
    client.files.download.side_effect = [
        _VIDEO_BYTES,
        RuntimeError("Error code: 503 - unavailable"),
        _VIDEO_BYTES,
        _VIDEO_BYTES,
    ]
    step = _step()
    with pytest.raises(ProviderError) as exc_info:
        provider.fetch_output("interaction-1", step)
    assert exc_info.value.error_code == ProviderErrorCode.SERVER_ERROR
    assert list(tmp_path.iterdir()) == []

    provider.fetch_output("interaction-1", step)
    assert len(step.assets) == 2
    assert len(list(tmp_path.iterdir())) == 2


def test_fetch_output_raises_when_no_video_returned(omni):
    provider, client, _ = omni
    client.interactions.get.return_value = _interaction("completed", [])
    with pytest.raises(ProviderError, match="no video"):
        provider.fetch_output("interaction-1", _step())


@pytest.mark.parametrize("bad_step_id", ["../escape", "/abs/path", "not-a-uuid"])
def test_fetch_output_rejects_crafted_step_id(omni, bad_step_id):
    """Same #284 hardening as Veo: a crafted step_id can't escape output_dir."""
    provider, _, _ = omni
    step = _step()
    step.step_id = bad_step_id
    with pytest.raises(ProviderError, match="Invalid step_id"):
        provider.fetch_output("interaction-1", step)


def test_invoke_full_lifecycle(omni):
    provider, client, _ = omni
    result = provider.invoke(_step())
    assert result.status == StepStatus.SUCCEEDED
    assert len(result.assets) == 1
    # One status read: poll caches the terminal result and fetch reuses it.
    assert client.interactions.get.call_count == 1


def test_submit_does_not_cache_a_finished_interaction(omni):
    """Only poll() feeds fetch_output(); a submit-only caller leaves no cache entry."""
    provider, client, _ = omni
    client.interactions.create.return_value = _interaction("completed", [_video_output()])
    provider.submit(_step())
    assert provider._get_cached_poll_result("interaction-1") is None


# --- catalog ---


@pytest.mark.parametrize("slug", ["gemini-omni-1.2-flash", "gemini-omni-1.1-flash"])
def test_omni_family_matches(slug):
    from genblaze_google._families import GOOGLE_OMNI_FAMILY

    assert GOOGLE_OMNI_FAMILY.pattern.match(slug)


@pytest.mark.parametrize(
    "slug", ["gemini-2.5-flash", "gemini-nano-banana-2.1", "veo-3.1-generate-001"]
)
def test_omni_family_rejects_other_models(slug):
    from genblaze_google._families import GOOGLE_OMNI_FAMILY

    assert not GOOGLE_OMNI_FAMILY.pattern.match(slug)


def test_omni_family_advertises_current_model():
    from genblaze_google._families import GOOGLE_OMNI_FAMILY

    assert GOOGLE_OMNI_FAMILY.example_slugs == ("gemini-omni-1.2-flash",)


class TestOmniCompliance(ProviderComplianceTests):
    """Verify GeminiOmniVideoProvider satisfies the genblaze provider contract."""

    expects_cost = False

    def make_provider(self):
        from genblaze_google import GeminiOmniVideoProvider

        provider = GeminiOmniVideoProvider(api_key="test-key")
        provider._client = _make_client()
        return provider

    def make_step(self):
        return _step()
