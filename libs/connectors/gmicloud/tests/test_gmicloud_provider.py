"""Tests for GMICloudVideoProvider (mocked — no real API calls)."""

from __future__ import annotations

import json
import time
from unittest.mock import MagicMock
from urllib.parse import urlparse

import pytest
from genblaze_core.exceptions import ProviderError
from genblaze_core.models.enums import Modality, ProviderErrorCode, StepStatus
from genblaze_core.models.step import Step
from genblaze_core.providers.base import SubmitResult
from genblaze_core.testing import ProviderComplianceTests

from .conftest import make_mock_http_client


@pytest.fixture
def provider():
    from genblaze_gmicloud import GMICloudVideoProvider

    p = GMICloudVideoProvider(api_key="test-api-key-123")
    p._http_client = make_mock_http_client(
        outcome_url="https://gmicloud-output.com/video.mp4",
    )
    return p


# --- Submit ---


def test_submit_returns_submit_result(provider):
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="a sunset")
    result = provider.submit(step)
    assert isinstance(result, SubmitResult)
    assert result.prediction_id == "req-abc123"


def test_submit_forwards_params(provider):
    step = Step(
        provider="gmicloud",
        model="kling-text2video-v1.6-pro",
        prompt="test",
        params={"duration": 10, "cfg_scale": 0.5},
    )
    provider.submit(step)
    body = provider._http_client.post.call_args.kwargs.get("json")
    assert body["payload"]["duration"] == 10
    assert body["payload"]["cfg_scale"] == 0.5


def test_submit_forwards_negative_prompt_from_step_field(provider):
    """Pipeline hoists negative_prompt out of params onto the Step field."""
    step = Step(
        provider="gmicloud",
        model="kling-text2video-v1.6-pro",
        prompt="a sunset",
        negative_prompt="blurry, low-res",
    )
    provider.submit(step)
    body = provider._http_client.post.call_args.kwargs.get("json")
    assert body["payload"]["negative_prompt"] == "blurry, low-res"


def test_submit_image_to_video(provider):
    from genblaze_core.models.asset import Asset

    step = Step(
        provider="gmicloud",
        model="kling-image2video-v1.6-pro",
        prompt="animate this",
        inputs=[Asset(url="https://example.com/image.png", media_type="image/png")],
    )
    provider.submit(step)
    body = provider._http_client.post.call_args.kwargs.get("json")
    assert body["payload"]["image"] == "https://example.com/image.png"


@pytest.mark.parametrize("duration", [3, "3", 3.0])
def test_submit_kling_turbo_routes_input_to_first_frame(provider, duration):
    from genblaze_core.models.asset import Asset

    step = Step(
        provider="gmicloud",
        model="kling-3.0-turbo-i2v",
        prompt="Slow push toward a trail bottle",
        params={"duration": duration, "resolution": "720p"},
        inputs=[Asset(url="https://example.com/anchor.png", media_type="image/png")],
    )

    provider.submit(step)

    assert provider._http_client.post.call_args.kwargs["json"] == {
        "model": "kling-3.0-turbo-i2v",
        "payload": {
            "prompt": "Slow push toward a trail bottle",
            "first_frame": "https://example.com/anchor.png",
            "duration": "3",
            "resolution": "720p",
        },
    }


@pytest.mark.parametrize("field", ["first_frame", "image", "image_url"])
def test_kling_turbo_respects_an_explicit_first_frame(provider, field):
    from genblaze_core.models.asset import Asset

    step = Step(
        provider="gmicloud",
        model="kling-3.0-turbo-i2v",
        params={field: "https://example.com/selected.png"},
        inputs=[Asset(url="https://example.com/chained.png", media_type="image/png")],
    )

    assert provider.prepare_payload(step) == {"first_frame": "https://example.com/selected.png"}


def test_kling_turbo_pipeline_routes_an_external_image(provider, monkeypatch):
    from genblaze_core import Pipeline
    from genblaze_core.models.asset import Asset

    submit = provider.submit

    def submit_without_wait(step, config=None):
        result = submit(step, config)
        return SubmitResult(prediction_id=result.prediction_id)

    monkeypatch.setattr(provider, "submit", submit_without_wait)
    source = Asset(url="https://example.com/anchor.png", media_type="image/png", sha256="a" * 64)
    run, _ = (
        Pipeline("kling-turbo-test")
        .step(
            provider,
            model="KLING-3.0-TURBO-I2V",
            modality=Modality.VIDEO,
            external_inputs=[source],
            duration=15,
            resolution="1080P",
        )
        .run(timeout=5, raise_on_failure=True)
    )

    assert run.steps[0].status == StepStatus.SUCCEEDED
    assert run.steps[0].assets[0].media_type == "video/mp4"
    assert provider._http_client.post.call_args.kwargs["json"] == {
        "model": "kling-3.0-turbo-i2v",
        "payload": {"first_frame": source.url, "duration": "15", "resolution": "1080p"},
    }


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({}, "first_frame"),
        ({"first_frame": ""}, "first_frame"),
        ({"first_frame": "https://example.com/anchor.png", "duration": 2}, "duration"),
        ({"first_frame": "https://example.com/anchor.png", "duration": 16}, "duration"),
        ({"first_frame": "https://example.com/anchor.png", "duration": 3.5}, "duration"),
        ({"first_frame": "https://example.com/anchor.png", "resolution": "4K"}, "resolution"),
        ({"first_frame": "https://example.com/anchor.png", "resolution": 1080}, "resolution"),
    ],
)
def test_kling_turbo_rejects_invalid_parameters_without_submitting(provider, params, field):
    step = Step(provider="gmicloud", model="kling-3.0-turbo-i2v", params=params)

    with pytest.raises(ProviderError, match=field) as exc_info:
        provider.submit(step)

    assert exc_info.value.error_code == ProviderErrorCode.INVALID_INPUT
    provider._http_client.post.assert_not_called()


# --- Poll ---


def test_poll_returns_true_on_success(provider):
    assert provider.poll("req-abc123") is True


def test_poll_returns_false_on_processing(provider):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"request_id": "req-abc123", "status": "processing"}
    provider._http_client.get.return_value = resp
    assert provider.poll("req-abc123") is False


def test_poll_returns_true_on_failed(provider):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"status": "failed", "error": "Content policy violation"}
    provider._http_client.get.return_value = resp
    assert provider.poll("req-abc123") is True


# --- Poll stall ceiling (issue #262) ---


def _processing_provider(max_poll_seconds):
    """Provider whose poll endpoint is wedged in 'processing' forever."""
    from genblaze_gmicloud import GMICloudVideoProvider

    p = GMICloudVideoProvider(api_key="test-api-key-123", max_poll_seconds=max_poll_seconds)
    client = make_mock_http_client(outcome_url="https://gmicloud-output.com/video.mp4")
    processing = MagicMock()
    processing.status_code = 200
    processing.json.return_value = {"request_id": "req-abc123", "status": "processing"}
    client.get.return_value = processing
    p._http_client = client
    return p


def test_poll_raises_timeout_when_stalled_past_ceiling():
    p = _processing_provider(max_poll_seconds=1.0)
    # Pretend this request has been polling far longer than the ceiling.
    p._poll_first_seen["req-abc123"] = time.monotonic() - 100.0
    with pytest.raises(ProviderError) as exc_info:
        p.poll("req-abc123")
    assert exc_info.value.error_code == ProviderErrorCode.TIMEOUT
    msg = str(exc_info.value)
    assert "req-abc123" in msg
    assert "processing" in msg


def test_poll_does_not_raise_before_ceiling():
    p = _processing_provider(max_poll_seconds=1800.0)
    # First poll seeds the deadline; well within the window → not done, no raise.
    assert p.poll("req-abc123") is False
    assert p.poll("req-abc123") is False


def test_poll_ceiling_disabled_when_none():
    p = _processing_provider(max_poll_seconds=None)
    p._poll_first_seen["req-abc123"] = time.monotonic() - 100_000.0
    # No ceiling → never raises, just keeps reporting "not done".
    assert p.poll("req-abc123") is False


def test_poll_terminal_clears_first_seen(provider):
    # The provider fixture's mock GET returns status "success".
    assert provider.poll("req-abc123") is True
    assert "req-abc123" not in provider._poll_first_seen


def test_poll_ceiling_is_per_prediction_id():
    p = _processing_provider(max_poll_seconds=1.0)
    p._poll_first_seen["req-old"] = time.monotonic() - 100.0
    # A fresh id is tracked independently and stays within its own window.
    assert p.poll("req-fresh") is False
    assert "req-fresh" in p._poll_first_seen
    with pytest.raises(ProviderError):
        p.poll("req-old")


def test_stalled_job_terminates_as_failed_step(monkeypatch):
    # A wedged job with a large caller timeout must still terminate — the
    # connector ceiling, not the caller's timeout, is what ends it (#262).
    monkeypatch.setattr("genblaze_core.providers.base.time.sleep", lambda *a, **k: None)
    p = _processing_provider(max_poll_seconds=1.0)
    p.poll_interval = 0.0

    # Suppress the estimated_seconds initial delay (same idiom as the
    # compliance harness at the bottom of this file).
    original_submit = p.submit

    def fast_submit(step, config=None):
        r = original_submit(step, config)
        r.estimated_seconds = None
        return r

    p.submit = fast_submit
    # Pre-age the request so the ceiling trips on the first poll.
    p._poll_first_seen["req-abc123"] = time.monotonic() - 100.0

    step = Step(provider="gmicloud", model="seedance-2-0-260128", prompt="a 60s sunset")
    result = p.invoke(step, {"timeout": 3600.0})
    assert result.status == StepStatus.FAILED
    assert result.error_code == ProviderErrorCode.TIMEOUT


# --- Fetch output ---


def test_fetch_output_attaches_asset(provider):
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="a sunset")
    result = provider.fetch_output("req-abc123", step)
    assert len(result.assets) == 1
    assert result.assets[0].media_type == "video/mp4"
    _host = urlparse(result.assets[0].url).hostname or ""
    assert _host == "gmicloud-output.com" or _host.endswith(".gmicloud-output.com")


def test_poll_then_fetch_failed(provider):
    failed_resp = MagicMock()
    failed_resp.status_code = 200
    failed_resp.json.return_value = {"status": "failed", "error": "Content policy violation"}
    provider._http_client.get.return_value = failed_resp
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="bad")
    with pytest.raises(ProviderError, match="Content policy violation"):
        provider.fetch_output("req-abc123", step)


def test_fetch_output_cancelled_raises(provider):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"status": "cancelled"}
    provider._http_client.get.return_value = resp
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="test")
    with pytest.raises(ProviderError, match="cancelled"):
        provider.fetch_output("req-abc123", step)


def test_fetch_output_raises_on_unexpected_status(provider):
    # A non-success status reaching fetch must produce a clear terminal error
    # naming the status — not a vague "no video URL found".
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"status": "processing", "outcome": {}}
    provider._http_client.get.return_value = resp
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="test")
    with pytest.raises(ProviderError, match="processing"):
        provider.fetch_output("req-abc123", step)


def test_invoke_full_lifecycle(provider):
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="a sunset")
    result = provider.invoke(step)
    assert result.status == StepStatus.SUCCEEDED
    assert len(result.assets) == 1


# --- Cost ---


def test_cost_none_by_default(provider):
    """SDK no longer ships pricing for GMICloud as of genblaze-core 0.3.0."""
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="a sunset")
    result = provider.fetch_output("req-abc123", step)
    assert result.cost_usd is None


def test_cost_none_unknown_model(provider):
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="unknown-model", prompt="a sunset")
    result = provider.fetch_output("req-abc123", step)
    assert result.cost_usd is None


def test_cost_tracked_with_user_registered_per_unit(provider):
    """User-registered per-unit pricing flows through compute_cost."""
    from genblaze_core.providers import per_unit

    # Fork before mutating so the test doesn't pollute models_default().
    provider._models = provider.models.fork()
    provider.models.register_pricing("kling-text2video-v1.6-pro", per_unit(0.098))
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="a sunset")
    result = provider.fetch_output("req-abc123", step)
    assert result.cost_usd == pytest.approx(0.098)


def test_cost_tracked_with_user_registered_per_second(provider):
    """Per-second strategies still compose — user wires the rate via
    register_pricing(). See docs/reference/pricing-recipes.md for the
    canonical Seedance 2.0 recipe."""
    from genblaze_core.providers import PricingContext, PricingStrategy

    def per_duration(rate: float) -> PricingStrategy:
        def s(ctx: PricingContext) -> float | None:
            dur = ctx.step.params.get("duration")
            return rate * float(dur) if dur is not None else None

        return s

    provider._models = provider.models.fork()
    provider.models.register_pricing("seedance-2-0-260128", per_duration(0.052))
    provider.poll("req-abc123")
    step = Step(
        provider="gmicloud",
        model="seedance-2-0-260128",
        prompt="a sunset",
        params={"duration": 10},
    )
    result = provider.fetch_output("req-abc123", step)
    assert result.cost_usd == pytest.approx(0.052 * 10)


# --- Video metadata ---


def test_video_metadata_no_audio(provider):
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="test")
    result = provider.fetch_output("req-abc123", step)
    assert result.assets[0].video is not None
    assert result.assets[0].video.has_audio is False


def test_veo3_model_has_audio_metadata(provider):
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="veo3", prompt="test")
    result = provider.fetch_output("req-abc123", step)
    asset = result.assets[0]
    assert asset.video.has_audio is True
    assert asset.audio is not None
    assert asset.audio.codec == "aac"
    assert len(asset.tracks) == 2


def test_veo3_legacy_slug_no_longer_alias_resolves(provider):
    """Soft-launch clean break (genblaze-core 0.3.0): the SDK no longer
    registers per-slug PascalCase ``deprecated_aliases``. ``Veo3``
    passes through to the wire as-is — no alias redirect, no
    DeprecationWarning. The audio metadata heuristic in
    ``_HAS_AUDIO_MODELS`` keys off the canonical lowercase id only."""
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="Veo3", prompt="test")
    result = provider.fetch_output("req-abc123", step)
    # Audio metadata not auto-attached for the PascalCase form (the
    # _HAS_AUDIO_MODELS frozenset is canonical-lowercase-only).
    assert result.assets, "fetch_output should still produce an asset"


# --- Provider payload ---


def test_provider_payload_populated(provider):
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="test")
    result = provider.fetch_output("req-abc123", step)
    assert result.provider_payload["gmicloud"]["request_id"] == "req-abc123"
    assert result.provider_payload["gmicloud"]["status"] == "success"


def test_credentials_not_in_provider_payload(provider):
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="test")
    result = provider.fetch_output("req-abc123", step)
    assert "test-api-key-123" not in json.dumps(result.provider_payload)


# --- SSRF ---


def test_asset_url_rejects_non_https(provider):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "status": "success",
        "outcome": {"media_urls": [{"url": "file:///etc/passwd"}]},
    }
    provider._http_client.get.return_value = resp
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="test")
    with pytest.raises(ProviderError, match="Unsafe asset URL"):
        provider.fetch_output("req-abc123", step)


def test_asset_url_rejects_http(provider):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "status": "success",
        "outcome": {"media_urls": [{"url": "http://169.254.169.254/latest/meta-data/"}]},
    }
    provider._http_client.get.return_value = resp
    provider.poll("req-abc123")
    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="test")
    with pytest.raises(ProviderError, match="Unsafe asset URL"):
        provider.fetch_output("req-abc123", step)


def test_chain_input_rejects_http_url(provider):
    from genblaze_core.models.asset import Asset

    step = Step(
        provider="gmicloud",
        model="kling-image2video-v1.6-pro",
        prompt="animate",
        inputs=[Asset(url="http://evil.com/payload.bin", media_type="image/png")],
    )
    with pytest.raises(ProviderError, match="[Uu]nsafe"):
        provider.submit(step)


# --- Error mapping ---


def test_error_mapping_auth():
    from genblaze_gmicloud._errors import map_gmicloud_error

    assert (
        map_gmicloud_error(Exception("unauthorized: invalid credentials"))
        == ProviderErrorCode.AUTH_FAILURE
    )


def test_error_mapping_forbidden():
    from genblaze_gmicloud._errors import map_gmicloud_error

    assert map_gmicloud_error(Exception("forbidden")) == ProviderErrorCode.AUTH_FAILURE


def test_error_mapping_rate_limit():
    from genblaze_gmicloud._errors import map_gmicloud_error

    result = map_gmicloud_error(Exception("too many"), status_code=429)
    assert result == ProviderErrorCode.RATE_LIMIT


def test_error_mapping_server_error():
    from genblaze_gmicloud._errors import map_gmicloud_error

    assert map_gmicloud_error(Exception("fail"), status_code=502) == ProviderErrorCode.SERVER_ERROR


def test_error_mapping_invalid_input():
    from genblaze_gmicloud._errors import map_gmicloud_error

    assert map_gmicloud_error(Exception("bad"), status_code=400) == ProviderErrorCode.INVALID_INPUT


def test_error_mapping_content_policy_wins_over_400():
    """A 400 that carries a safety / policy message is CONTENT_POLICY, not INVALID_INPUT."""
    from genblaze_gmicloud._errors import map_gmicloud_error

    assert (
        map_gmicloud_error(Exception("prompt rejected by safety filter"), status_code=400)
        == ProviderErrorCode.CONTENT_POLICY
    )
    assert (
        map_gmicloud_error(Exception("content policy violation"), status_code=400)
        == ProviderErrorCode.CONTENT_POLICY
    )


def test_submit_unwraps_json_error_body(provider):
    """A JSON ``{"error": "..."}`` body is surfaced without double-wrapping."""
    err_resp = MagicMock()
    err_resp.status_code = 500
    err_resp.text = '{"error":"Backend error (400). Please try again."}'
    err_resp.json.return_value = {"error": "Backend error (400). Please try again."}
    provider._http_client.post.return_value = err_resp

    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="x")
    with pytest.raises(ProviderError) as exc_info:
        provider.submit(step)
    msg = str(exc_info.value)
    assert "Backend error (400). Please try again." in msg
    # Must not be double-encoded: the raw JSON body should not appear.
    assert '{"error"' not in msg


def test_submit_passes_pascalcase_slug_through_unchanged(provider):
    """Soft-launch clean break: the SDK no longer canonicalizes
    PascalCase ids via ``deprecated_aliases``. The slug goes to the
    wire verbatim. Users who need the lowercase form should pass it
    directly; users for whom GMICloud actually accepts PascalCase get
    that behavior natively now."""
    step = Step(provider="gmicloud", model="Kling-Text2Video-V1.6-Pro", prompt="x")
    provider.submit(step)
    body = provider._http_client.post.call_args.kwargs.get("json")
    assert body["model"] == "Kling-Text2Video-V1.6-Pro"


def test_submit_passes_non_json_body_through(provider):
    """Plain-text error bodies pass through unchanged."""
    err_resp = MagicMock()
    err_resp.status_code = 500
    err_resp.text = "upstream gateway timeout"
    provider._http_client.post.return_value = err_resp

    step = Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="x")
    with pytest.raises(ProviderError, match="upstream gateway timeout"):
        provider.submit(step)


def test_error_mapping_status_code_priority():
    from genblaze_gmicloud._errors import map_gmicloud_error

    result = map_gmicloud_error(Exception("unauthorized"), status_code=429)
    assert result == ProviderErrorCode.RATE_LIMIT


# --- Parameter pipeline (spec-driven via prepare_payload) ---


def test_duration_coerced_to_int(provider):
    step = Step(
        provider="gmicloud",
        model="kling-text2video-v1.6-pro",
        prompt="t",
        params={"duration": "10"},
    )
    assert provider.prepare_payload(step)["duration"] == 10


def _assert_invalid_duration(provider, model: str, duration):
    step = Step(
        provider="gmicloud",
        model=model,
        prompt="t",
        params={"duration": duration},
    )

    with pytest.raises(ProviderError) as exc_info:
        provider.prepare_payload(step)

    msg = str(exc_info.value)
    assert exc_info.value.error_code == ProviderErrorCode.INVALID_INPUT
    assert "duration" in msg
    assert "Failed to coerce" not in msg
    assert "invalid literal for int()" not in msg


@pytest.mark.parametrize("duration", [5.5, 8.9])
@pytest.mark.parametrize("model", ["kling-text2video-v1.6-pro", "pixverse-v5.6-t2v"])
def test_fractional_duration_rejected_without_truncation(provider, duration, model):
    _assert_invalid_duration(provider, model, duration)


@pytest.mark.parametrize("model", ["kling-text2video-v1.6-pro", "pixverse-v5.6-t2v"])
def test_fractional_duration_string_rejected_with_typed_error(provider, model):
    _assert_invalid_duration(provider, model, "7.5")


@pytest.mark.parametrize("duration", [0, -1, 61, 10**9])
@pytest.mark.parametrize("model", ["kling-text2video-v1.6-pro", "pixverse-v5.6-t2v"])
def test_out_of_range_duration_rejected(provider, duration, model):
    _assert_invalid_duration(provider, model, duration)


@pytest.mark.parametrize("duration", [0, -1, 61, 10**9])
@pytest.mark.parametrize("model", ["kling-text2video-v1.6-pro", "pixverse-v5.6-t2v"])
def test_invalid_duration_does_not_submit_http_request(provider, duration, model):
    step = Step(
        provider="gmicloud",
        model=model,
        prompt="t",
        params={"duration": duration},
    )

    with pytest.raises(ProviderError) as exc_info:
        provider.submit(step)

    assert exc_info.value.error_code == ProviderErrorCode.INVALID_INPUT
    provider._http_client.post.assert_not_called()


def test_guidance_scale_aliased_to_cfg_scale(provider):
    step = Step(
        provider="gmicloud",
        model="kling-text2video-v1.6-pro",
        prompt="t",
        params={"guidance_scale": 0.7},
    )
    result = provider.prepare_payload(step)
    assert result["cfg_scale"] == 0.7
    assert "guidance_scale" not in result


def test_prepare_payload_is_idempotent_for_normalized_params(provider):
    step = Step(
        provider="gmicloud",
        model="kling-text2video-v1.6-pro",
        prompt="t",
        params={"duration": 10, "cfg_scale": 0.7},
    )
    once = provider.prepare_payload(step)
    # Re-running against already-normalized params produces the same dict.
    step2 = Step(provider="gmicloud", model=step.model, prompt="t", params=once)
    assert provider.prepare_payload(step2) == once


# --- Seedance FLF2V / I2V (#175) ---


def test_seedance_flf2v_maps_both_frames(provider):
    """Both frames of a Seedance first/last-frame step must reach the wire
    under GMI's documented ``first_frame``/``last_frame`` names — the
    permissive fallback silently dropped the second frame (#175)."""
    from genblaze_core.models.asset import Asset

    step = Step(
        provider="gmicloud",
        model="seedance-2-0-260128",
        prompt="bridge",
        inputs=[
            Asset(url="https://example.com/first.png", media_type="image/png"),
            Asset(url="https://example.com/last.png", media_type="image/png"),
        ],
    )
    result = provider.prepare_payload(step)
    assert result == {
        "prompt": "bridge",
        "first_frame": "https://example.com/first.png",
        "last_frame": "https://example.com/last.png",
    }


def test_seedance_single_image_maps_to_first_frame(provider):
    """A single-image Seedance call (I2V, no last frame) still maps to
    ``first_frame`` — GMI's documented I2V parameter for Seedance."""
    from genblaze_core.models.asset import Asset

    step = Step(
        provider="gmicloud",
        model="seedance-1-0-pro-fast-251015",
        prompt="animate this",
        inputs=[Asset(url="https://example.com/first.png", media_type="image/png")],
    )
    result = provider.prepare_payload(step)
    assert result == {
        "prompt": "animate this",
        "first_frame": "https://example.com/first.png",
    }


def test_unknown_video_model_still_hits_fallback(provider):
    """A genuinely-unknown video slug still routes through the permissive
    fallback's single ``image`` slot — only Seedance was pulled out of it."""
    from genblaze_core.models.asset import Asset

    step = Step(
        provider="gmicloud",
        model="totally-unknown-video-slug-v9",
        prompt="t",
        inputs=[Asset(url="https://example.com/first.png", media_type="image/png")],
    )
    result = provider.prepare_payload(step)
    assert result["image"] == "https://example.com/first.png"


# --- Passthrough ---


def test_unknown_model_passthrough(provider):
    step = Step(provider="gmicloud", model="SomeNewModel-v99", prompt="test")
    result = provider.submit(step)
    assert isinstance(result, SubmitResult)


# --- Compliance ---


class TestGMICloudCompliance(ProviderComplianceTests):
    # SDK no longer ships pricing for GMICloud (genblaze-core 0.3.0).
    # Users wire pricing via register_pricing(); see docs/reference/pricing-recipes.md.
    expects_cost = False

    def make_provider(self):
        from genblaze_gmicloud import GMICloudVideoProvider

        p = GMICloudVideoProvider(api_key="test-compliance-key")
        p._http_client = make_mock_http_client(
            outcome_url="https://gmicloud-output.com/video.mp4",
        )
        p.poll_interval = 0.0

        # Suppress initial_delay sleep in _attempt_once
        original_submit = p.submit

        def fast_submit(step, config=None):
            r = original_submit(step, config)
            r.estimated_seconds = None
            return r

        p.submit = fast_submit
        return p

    def make_step(self):
        return Step(provider="gmicloud", model="kling-text2video-v1.6-pro", prompt="test prompt")
