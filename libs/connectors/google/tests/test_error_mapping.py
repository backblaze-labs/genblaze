"""Tests for genblaze_google._errors.map_google_error."""

from __future__ import annotations

import pytest
from genblaze_core.models.enums import ProviderErrorCode
from genblaze_google._errors import map_google_error


def test_content_policy_safety():
    assert (
        map_google_error(Exception("PROMPT_BLOCKED_BY_SAFETY")) == ProviderErrorCode.CONTENT_POLICY
    )


def test_content_policy_responsible_ai():
    assert (
        map_google_error(Exception("RESPONSIBLEAI policy violation"))
        == ProviderErrorCode.CONTENT_POLICY
    )


def test_content_policy_content_filter():
    assert (
        map_google_error(Exception("output was content_filter-rejected"))
        == ProviderErrorCode.CONTENT_POLICY
    )


def test_rate_limit_still_classifies():
    assert map_google_error(Exception("RESOURCE_EXHAUSTED 429")) == ProviderErrorCode.RATE_LIMIT


def test_generate_content_kwarg_error_not_misclassified_as_rate_limit():
    """ "rate" is a substring of "generate"/"generateContent" — a bare `"rate" in msg`
    check would wrongly retry this deterministic TypeError as a 429 (#221 follow-up)."""
    exc = TypeError("generate_content() got an unexpected keyword argument 'foo'")
    assert map_google_error(exc) != ProviderErrorCode.RATE_LIMIT


def test_model_not_found_for_generate_content_not_misclassified_as_rate_limit():
    exc = Exception(
        "404 NOT_FOUND. models/gemini-x is not found or is not supported for generateContent."
    )
    assert map_google_error(exc) != ProviderErrorCode.RATE_LIMIT


def test_auth_failure():
    assert map_google_error(Exception("403 permission denied")) == ProviderErrorCode.AUTH_FAILURE


def test_unknown_fallback():
    assert map_google_error(Exception("mystery failure")) == ProviderErrorCode.UNKNOWN


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        # google-genai's Interactions client raises its own exception family
        # (google.genai._interactions._exceptions) with these messages.
        ("Request timed out.", ProviderErrorCode.TIMEOUT),
        ("Connection error.", ProviderErrorCode.TIMEOUT),
        ("Error code: 502", ProviderErrorCode.SERVER_ERROR),
        ("Error code: 503", ProviderErrorCode.SERVER_ERROR),
        ("Error code: 504", ProviderErrorCode.SERVER_ERROR),
    ],
)
def test_transient_interactions_errors_are_retryable(message, expected):
    assert map_google_error(Exception(message)) == expected


@pytest.mark.parametrize("message", ["used 5030 tokens", "file id 15029", "offset 2500"])
def test_status_digits_inside_other_numbers_are_not_server_errors(message):
    """A 5xx code must stand alone; ids and counts that contain one stay UNKNOWN."""
    assert map_google_error(Exception(message)) == ProviderErrorCode.UNKNOWN
