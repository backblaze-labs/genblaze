"""OTel span parentage: step and provider spans nest under the run span (#89).

Runs only when the OpenTelemetry SDK is installed; genblaze itself depends on
``opentelemetry-api`` alone, so the SDK is a test-time extra here.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterator
from typing import Any

import pytest

pytest.importorskip("opentelemetry.sdk")

from genblaze_core.exceptions import ProviderError  # noqa: E402
from genblaze_core.models.asset import Asset  # noqa: E402
from genblaze_core.models.enums import ProviderErrorCode, StepStatus  # noqa: E402
from genblaze_core.models.step import Step  # noqa: E402
from genblaze_core.observability.span import StepSpan  # noqa: E402
from genblaze_core.observability.tracer import CompositeTracer, OTelTracer  # noqa: E402
from genblaze_core.pipeline import Pipeline  # noqa: E402
from genblaze_core.providers.base import BaseProvider  # noqa: E402
from opentelemetry import trace  # noqa: E402
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)
from opentelemetry.trace import (  # noqa: E402
    NonRecordingSpan,
    SpanContext,
    StatusCode,
    TraceFlags,
)


@pytest.fixture(scope="session")
def _session_exporter() -> InMemorySpanExporter:
    # The global TracerProvider can be set once per process; reuse an SDK
    # provider another test already installed rather than silently losing ours.
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


@pytest.fixture
def exporter(_session_exporter: InMemorySpanExporter) -> Iterator[InMemorySpanExporter]:
    _session_exporter.clear()
    yield _session_exporter
    _session_exporter.clear()


class _OKProvider(BaseProvider):
    name = "mock"

    def submit(self, step, config=None) -> Any:
        return "pred"

    def poll(self, prediction_id, config=None) -> bool:
        return True

    def fetch_output(self, prediction_id, step):
        step.assets.append(Asset(url="https://x.test/a.png", media_type="image/png"))
        return step


class _SlowProvider(_OKProvider):
    """Blocks in poll (run via asyncio.to_thread) so concurrent runs interleave."""

    def poll(self, prediction_id, config=None) -> bool:
        time.sleep(0.02)
        return True


class _FallbackProvider(_OKProvider):
    """Fails ``bad`` with MODEL_ERROR so the pipeline retries on ``good``."""

    def submit(self, step, config=None) -> Any:
        if step.model == "bad":
            raise ProviderError("model not found", error_code=ProviderErrorCode.MODEL_ERROR)
        return "pred"


class _RaisingProvider(_OKProvider):
    """``invoke`` itself raises, escaping BaseProvider's error capture."""

    def invoke(self, step, config=None):
        raise RuntimeError("invoke exploded")


def _by_name(spans: tuple[ReadableSpan, ...], name: str) -> list[ReadableSpan]:
    return [s for s in spans if s.name == name]


def _parent_id(span: ReadableSpan) -> int | None:
    return span.parent.span_id if span.parent is not None else None


def _assert_context_clean(tracer: OTelTracer) -> None:
    """No span left current and no tracer bookkeeping left behind."""
    assert trace.get_current_span() is trace.INVALID_SPAN
    assert tracer._run_spans == {}
    assert tracer._step_spans == {}
    assert tracer._step_scopes == {}


def test_sequential_run_is_one_trace_with_nested_steps(exporter: InMemorySpanExporter) -> None:
    tracer = OTelTracer()
    (
        Pipeline("seq", tracer=tracer)
        .step(_OKProvider(), model="m1", prompt="p")
        .step(_OKProvider(), model="m2", prompt="p")
        .run(raise_on_failure=False)
    )

    spans = exporter.get_finished_spans()
    assert len(spans) == 5
    assert len({s.context.trace_id for s in spans}) == 1

    (run_span,) = _by_name(spans, "pipeline:seq")
    assert run_span.parent is None
    for model in ("m1", "m2"):
        (step_span,) = _by_name(spans, f"step:mock/{model}")
        (provider_span,) = _by_name(spans, f"mock/{model}")
        assert _parent_id(step_span) == run_span.context.span_id
        # Provider-level StepSpan nests under the pipeline's step span.
        assert _parent_id(provider_span) == step_span.context.span_id
    _assert_context_clean(tracer)


def test_fallback_attempts_nest_under_one_step_span(exporter: InMemorySpanExporter) -> None:
    """Fallback gives the final Step a new step_id; the step span must still end."""
    tracer = OTelTracer()
    result = (
        Pipeline("fb", tracer=tracer)
        .step(_FallbackProvider(), model="bad", prompt="p", fallback_models=["good"])
        .run(raise_on_failure=False)
    )
    assert result.run.steps[0].status == StepStatus.SUCCEEDED

    spans = exporter.get_finished_spans()
    (step_span,) = _by_name(spans, "step:mock/bad")
    attempts = _by_name(spans, "mock/bad") + _by_name(spans, "mock/good")
    assert len(attempts) == 2
    assert all(_parent_id(s) == step_span.context.span_id for s in attempts)
    # The span name keeps the requested model; the model that ran is recorded.
    assert step_span.attributes["genblaze.final_model"] == "good"
    _assert_context_clean(tracer)


def _assert_one_trace_per_run(spans: tuple[ReadableSpan, ...], runs: int) -> None:
    run_spans = [s for s in spans if s.name.startswith("pipeline:")]
    assert len(run_spans) == runs
    by_trace = {s.context.trace_id: s for s in run_spans}
    assert len(by_trace) == runs  # every run is its own trace

    for span in spans:
        run_span = by_trace[span.context.trace_id]  # no span outside a run trace
        # Step spans carry run_id; it must match the run that owns the trace.
        if span.name.startswith("step:"):
            assert span.attributes["genblaze.run_id"] == run_span.attributes["genblaze.run_id"]
            assert _parent_id(span) == run_span.context.span_id
    for trace_id in by_trace:
        assert sum(1 for s in spans if s.context.trace_id == trace_id) == 3


def test_abatch_run_keeps_runs_in_separate_traces(exporter: InMemorySpanExporter) -> None:
    tracer = OTelTracer()
    pipe = Pipeline("batch", tracer=tracer).step(_SlowProvider(), model="m", prompt="p")

    asyncio.run(pipe.abatch_run(["a", "b", "c", "d"], max_concurrency=4, raise_on_failure=False))

    _assert_one_trace_per_run(exporter.get_finished_spans(), runs=4)
    _assert_context_clean(tracer)


def test_concurrent_steps_in_one_run_nest_under_their_own_step(
    exporter: InMemorySpanExporter,
) -> None:
    """chain=False arun gathers steps; each provider span keeps its own parent."""
    tracer = OTelTracer()
    pipe = (
        Pipeline("par", tracer=tracer)
        .step(_SlowProvider(), model="a", prompt="p")
        .step(_SlowProvider(), model="b", prompt="p")
        .step(_SlowProvider(), model="c", prompt="p")
    )

    asyncio.run(pipe.arun(raise_on_failure=False))

    spans = exporter.get_finished_spans()
    (run_span,) = _by_name(spans, "pipeline:par")
    assert {s.context.trace_id for s in spans} == {run_span.context.trace_id}
    for model in ("a", "b", "c"):
        (step_span,) = _by_name(spans, f"step:mock/{model}")
        (provider_span,) = _by_name(spans, f"mock/{model}")
        assert _parent_id(step_span) == run_span.context.span_id
        assert _parent_id(provider_span) == step_span.context.span_id
    _assert_context_clean(tracer)


def test_run_nests_under_caller_span(exporter: InMemorySpanExporter) -> None:
    """A run started inside the caller's span joins the caller's trace."""
    tracer = OTelTracer()
    with trace.get_tracer("app").start_as_current_span("request") as outer:
        Pipeline("inner", tracer=tracer).step(_OKProvider(), model="m", prompt="p").run(
            raise_on_failure=False
        )

    (run_span,) = _by_name(exporter.get_finished_spans(), "pipeline:inner")
    assert _parent_id(run_span) == outer.get_span_context().span_id


def test_unfallen_step_has_no_final_model(exporter: InMemorySpanExporter) -> None:
    tracer = OTelTracer()
    Pipeline("one", tracer=tracer).step(_OKProvider(), model="m", prompt="p").run(
        raise_on_failure=False
    )
    (step_span,) = _by_name(exporter.get_finished_spans(), "step:mock/m")
    assert "genblaze.final_model" not in step_span.attributes


@pytest.mark.parametrize("use_async", [False, True])
def test_batch_runs_join_caller_trace_as_siblings(
    exporter: InMemorySpanExporter, use_async: bool
) -> None:
    """Under an ambient span, each batch run is a sibling subtree of that span.

    Sync batch_run executes items sequentially in the caller's thread; abatch_run
    tasks copy the caller's context. Both therefore inherit the caller's span.
    """
    tracer = OTelTracer()
    pipe = Pipeline("b", tracer=tracer).step(_OKProvider(), model="m", prompt="p")
    with trace.get_tracer("app").start_as_current_span("request") as outer:
        if use_async:
            asyncio.run(pipe.abatch_run(["x", "y"], raise_on_failure=False))
        else:
            pipe.batch_run(["x", "y"], raise_on_failure=False)

    outer_ctx = outer.get_span_context()
    run_spans = _by_name(exporter.get_finished_spans(), "pipeline:b")
    assert len(run_spans) == 2
    assert {s.context.trace_id for s in run_spans} == {outer_ctx.trace_id}
    assert all(_parent_id(s) == outer_ctx.span_id for s in run_spans)
    _assert_context_clean(tracer)


def _remote_parent() -> NonRecordingSpan:
    """A traceparent-style remote span, as forwarded by an API-only app."""
    return NonRecordingSpan(
        SpanContext(
            trace_id=0x1234,
            span_id=0x5678,
            is_remote=True,
            trace_flags=TraceFlags(TraceFlags.SAMPLED),
        )
    )


def test_api_only_step_span_keeps_remote_parent_current(monkeypatch) -> None:
    """Without an SDK the span is INVALID_SPAN; attaching it would hide the parent."""
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_k: trace.NoOpTracer())
    remote = _remote_parent()
    with trace.use_span(remote):
        with StepSpan(name="noop") as span:
            assert span._otel_token is None
            assert trace.get_current_span() is remote
        assert trace.get_current_span() is remote


def test_api_only_otel_tracer_keeps_remote_parent_current() -> None:
    tracer = OTelTracer()
    tracer._tracer = trace.NoOpTracer()
    step = Step(provider="mock", model="m")
    remote = _remote_parent()
    with trace.use_span(remote):
        tracer.on_run_start("run-1", "noop")
        tracer.on_step_start("run-1", step, step_index=0, total_steps=1)
        assert trace.get_current_span() is remote
        tracer.on_step_end("run-1", step, duration_ms=1.0, step_index=0)
        tracer.on_run_end("run-1", _FakeResult())  # type: ignore[arg-type]
    _assert_context_clean(tracer)


class _FakeResult:
    """Minimal PipelineResult stand-in for driving on_run_end directly."""

    class run:  # noqa: N801
        status = "completed"

    class manifest:  # noqa: N801
        canonical_hash = "0" * 64


def test_invoke_error_ends_spans_and_detaches(
    exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    tracer = OTelTracer()
    pipe = Pipeline("err", tracer=tracer).step(_RaisingProvider(), model="m", prompt="p")

    with caplog.at_level(logging.ERROR, logger="opentelemetry.context"):
        # An exception escaping invoke() propagates out of run().
        with pytest.raises(RuntimeError, match="invoke exploded"):
            pipe.run(raise_on_failure=False)

    spans = exporter.get_finished_spans()
    (run_span,) = _by_name(spans, "pipeline:err")
    (step_span,) = _by_name(spans, "step:mock/m")
    assert _parent_id(step_span) == run_span.context.span_id
    # A failed detach is logged by OTel instead of raised.
    assert "Failed to detach context" not in caplog.text
    _assert_context_clean(tracer)


def test_repeated_step_start_ends_stale_span(exporter: InMemorySpanExporter) -> None:
    """A second on_step_start for one slot must not orphan the first span or token."""
    tracer = OTelTracer()
    first = Step(provider="mock", model="m")
    second = Step(provider="mock", model="m")
    tracer.on_run_start("run-1", "dup")
    tracer.on_step_start("run-1", first, step_index=0, total_steps=1)
    tracer.on_step_start("run-1", second, step_index=0, total_steps=1)
    tracer.on_step_end("run-1", second, duration_ms=1.0, step_index=0)

    assert len(_by_name(exporter.get_finished_spans(), "step:mock/m")) == 2
    # Ends the run span; context must be fully restored, with no stale entries.
    tracer._run_spans.pop("run-1").end()
    _assert_context_clean(tracer)


def test_composite_of_otel_tracers_detaches_lifo(exporter: InMemorySpanExporter) -> None:
    """Two context-attaching tracers must detach in reverse order, or one leaks."""
    first, second = OTelTracer(), OTelTracer()
    composite = CompositeTracer([first, second])
    Pipeline("two", tracer=composite).step(_OKProvider(), model="m", prompt="p").run(
        raise_on_failure=False
    )

    _assert_context_clean(first)
    _assert_context_clean(second)
    steps = _by_name(exporter.get_finished_spans(), "step:mock/m")
    assert len(steps) == 2


def test_step_span_is_current_inside_and_restored_on_error(
    exporter: InMemorySpanExporter,
) -> None:
    outer_ctx = trace.get_current_span()
    with pytest.raises(ValueError):
        with StepSpan(name="direct") as span:
            current = trace.get_current_span()
            assert current is span._otel_span
            raise ValueError("boom")

    assert trace.get_current_span() is outer_ctx
    (finished,) = exporter.get_finished_spans()
    assert finished.status.status_code is StatusCode.ERROR
