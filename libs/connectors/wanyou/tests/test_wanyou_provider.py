"""Tests for WanYouProvider (mocked; no billable requests)."""

from __future__ import annotations

import json

import httpx
import pytest
from genblaze_core.exceptions import ProviderError
from genblaze_core.models.asset import Asset
from genblaze_core.models.enums import Modality, ProviderErrorCode, StepStatus
from genblaze_core.models.step import Step
from genblaze_core.testing import ProviderComplianceTests
from genblaze_wanyou import WanYouProvider


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _provider(handler, **kwargs):
    return WanYouProvider(api_key="test-key", http_client=_client(handler), **kwargs)


def test_image_generation_and_edits_with_chain_inputs():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": [{"url": "https://cdn.lxmone.xyz/img-1.png"}]})

    provider = _provider(handler, poll_interval=0)

    # Text-to-image -> /v1/images/generations
    step_gen = Step(
        provider="wanyou",
        model="gpt-image-2.6-flare",
        modality=Modality.IMAGE,
        prompt="studio product shot",
        params={"size": "1024x1024"},
    )
    res_gen = provider.invoke(step_gen)
    assert res_gen.status == StepStatus.SUCCEEDED
    assert res_gen.assets[0].url == "https://cdn.lxmone.xyz/img-1.png"
    assert seen[0].url.path == "/v1/images/generations"
    assert seen[0].headers["authorization"] == "Bearer test-key"
    assert b"test-key" not in seen[0].content

    # Chain input -> /v1/images/edits
    step_edit = Step(
        provider="wanyou",
        model="seedream-5.5",
        modality=Modality.IMAGE,
        prompt="change lighting to sunset",
        inputs=[Asset(url="https://cdn.example.com/ref.png", media_type="image/png")],
    )
    res_edit = provider.invoke(step_edit)
    assert res_edit.status == StepStatus.SUCCEEDED
    assert seen[1].url.path == "/v1/images/edits"
    body = json.loads(seen[1].content.decode())
    assert body["images"] == ["https://cdn.example.com/ref.png"]


def test_video_protocol_a_and_protocol_b_routing():
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json={"id": "vid-123", "status": "queued"})

    provider = _provider(handler)
    step_a = Step(
        provider="wanyou",
        model="seedance-2.5-flash",
        modality=Modality.VIDEO,
        prompt="ocean waves",
        params={"seconds": 6, "resolution": "720p"},
    )
    assert provider.submit(step_a) == "vid-123"

    step_b = Step(
        provider="wanyou",
        model="seedance-2-5-hc",
        modality=Modality.VIDEO,
        prompt="mountain sunrise",
    )
    assert provider.submit(step_b) == "vid-123"
    assert paths == ["/v1/videos", "/v1/videos/generations"]


def test_submit_is_single_attempt_on_transport_failure():
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("ambiguous POST timeout", request=request)

    provider = _provider(handler)
    step = Step(provider="wanyou", model="seedance-2.5-flash", modality=Modality.VIDEO)
    result = provider.invoke(step)
    assert result.status == StepStatus.FAILED
    assert result.error_code == ProviderErrorCode.TIMEOUT
    assert attempts == 1


def test_poll_caches_terminal_result_and_falls_back_to_content_url():
    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        assert request.url.path == "/v1/videos/vid-3"
        return httpx.Response(200, json={"id": "vid-3", "status": "completed"})

    provider = _provider(handler)
    assert provider.poll("vid-3") is True
    step = Step(provider="wanyou", model="seedance-2.5-flash", modality=Modality.VIDEO)
    result = provider.fetch_output("vid-3", step)
    assert requests == 1
    assert result.assets[0].url == "https://lxmone.xyz/v1/videos/vid-3/content"
    assert result.assets[0].media_type == "video/mp4"
    assert result.assets[0].video is not None
    assert result.assets[0].video.codec == "h264"


def test_unverified_video_status_raises_without_resubmit():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "vid-u", "status": "unverified"})

    provider = _provider(handler)
    with pytest.raises(ProviderError, match="unverified"):
        provider.poll("vid-u")


def test_fetch_models_uses_public_catalog():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/docs/model-catalog"
        assert "authorization" not in request.headers
        return httpx.Response(
            200,
            json={
                "code": 0,
                "message": "success",
                "data": {
                    "models": [
                        {"name": "seedance-2.5-flash", "purpose": "video", "available": True},
                        {"name": "gpt-image-2.6-flare", "purpose": "image", "available": True},
                        {"name": "offline-video", "purpose": "video", "available": False},
                        {"name": "gpt-6.2-sol", "purpose": "language", "available": True},
                    ]
                },
            },
        )

    provider = _provider(handler)
    assert provider._fetch_models() == ["seedance-2.5-flash", "gpt-image-2.6-flare"]


def test_rejects_non_https_input_url_before_submit():
    provider = _provider(lambda request: pytest.fail("request should not be sent"))
    step = Step(
        provider="wanyou",
        model="seedream-5.5",
        modality=Modality.IMAGE,
        params={"image_url": "http://127.0.0.1/private.png"},
    )
    with pytest.raises(ProviderError):
        provider.submit(step)


def test_missing_key_fails_before_request():
    provider = WanYouProvider(api_key="", http_client=_client(lambda request: None))
    step = Step(provider="wanyou", model="seedance-2.5-flash", modality=Modality.VIDEO)
    with pytest.raises(ProviderError, match="WANYOU_API_KEY"):
        provider.submit(step)


class TestWanYouCompliance(ProviderComplianceTests):
    expects_cost = False

    def make_provider(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/docs/model-catalog":
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "models": [
                                {
                                    "name": "seedance-2.5-flash",
                                    "purpose": "video",
                                    "available": True,
                                },
                                {
                                    "name": "gpt-image-2.6-flare",
                                    "purpose": "image",
                                    "available": True,
                                },
                            ]
                        },
                    },
                )
            if request.method == "POST":
                return httpx.Response(200, json={"id": "vid-ok", "status": "queued"})
            return httpx.Response(
                200,
                json={
                    "id": "vid-ok",
                    "status": "completed",
                    "video_url": "https://cdn.lxmone.xyz/vid-ok.mp4",
                },
            )

        return _provider(handler, poll_interval=0)

    def make_step(self):
        return Step(
            provider="wanyou",
            model="seedance-2.5-flash",
            modality=Modality.VIDEO,
            prompt="test prompt",
        )

    def test_full_lifecycle(self):
        result = self.make_provider().invoke(self.make_step())
        assert result.status == StepStatus.SUCCEEDED


def test_close_releases_an_owned_http_client():
    provider = WanYouProvider(api_key="test-key")
    client = provider._client
    with provider:
        pass
    assert client.is_closed
    provider.close()


def test_close_leaves_an_injected_http_client_open():
    client = httpx.Client()
    provider = WanYouProvider(api_key="test-key", http_client=client)
    provider.close()
    assert not client.is_closed
    client.close()
