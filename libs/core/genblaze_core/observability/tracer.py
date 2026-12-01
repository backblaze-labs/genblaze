"""Tracer — pluggable observability backends for pipelines and agent loops.

A Tracer receives lifecycle hooks as a pipeline executes. Built-in
implementations:

- ``NoOpTracer`` — zero-cost default
- ``LoggingTracer`` — emits structured JSON via :class:`StructuredLogger`
- ``OTelTracer`` — creates OpenTelemetry run + step spans (soft dependency)
- ``CompositeTracer`` — fan-out to multiple tracers

Third-party tracers (LangSmith, Arize, Langfuse, etc.) implement ``Tracer``
and plug into ``Pipeline(tracer=...)`` or ``AgentLoop(tracer=...)``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from genblaze_core.observability.events import StepProgressEvent
from genblaze_core.observability.logger import StructuredLogger

if TYPE_CHECKING:
    from genblaze_core.models.step import Step
    from genblaze_core.observability.events import StreamEvent
    from genblaze_core.pipeline.result import PipelineResult

# Fallback logger used for tracer-internal errors — never propagated.
_trace_logger = logging.getLogger("genblaze.tracer")


class Tracer:
    """Base tracer interface — override the hooks you care about.

    Not an ABC because all hooks have safe no-op defaults: subclasses
    implement only what they need. Exceptions raised from any hook are
    swallowed by the pipeline — observability must never break execution.
    """

    def on_run_start(
        self,
        run_id: str,
        name: str | None,
        *,
        tenant_id: str | None = None,
        total_steps: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Called when a pipeline run begins."""

    def on_step_start(
        self,
        run_id: str,
        step: Step,
        *,
        step_index: int,
        total_steps: int,
    ) -> None:
        """Called immediately before a step is executed."""

    def on_event(self, event: StreamEvent) -> None:
        """Called for every StreamEvent (including progress ticks)."""

    def on_step_end(
        self,
        run_id: str,
        step: Step,
        *,
        duration_ms: float,
        step_index: int,
    ) -> None:
        """Called after a step completes (success or failure)."""

    def on_run_end(self, run_id: str, result: PipelineResult) -> None:
        """Called when a pipeline run finishes."""


class NoOpTracer(Tracer):
    """Default tracer — does nothing. Zero cost."""


class LoggingTracer(Tracer):
    """Emit structured JSON events via :class:`StructuredLogger`.

    Drop-in replacement for the legacy ``structured_log=True`` path.
    Default logger name is ``genblaze.pipeline`` to preserve the
    log-channel name callers already scrape.
    """

    def __init__(self, logger: StructuredLogger | None = None) -> None:
        self._logger = logger or StructuredLogger("genblaze.pipeline")

    def on_run_start(
        self,
        run_id: str,
        name: str | None,
        *,
        tenant_id: str | None = None,
        total_steps: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self._logger.info(
            "pipeline.start",
            run_id=run_id,
            name=name,
            tenant_id=tenant_id,
            total_steps=total_steps,
        )

    def on_step_end(
        self,
        run_id: str,
        step: Step,
        *,
        duration_ms: float,
        step_index: int,
    ) -> None:
        self._logger.info(
            "step.completed",
            run_id=run_id,
            step_id=step.step_id,
            step_index=step_index,
            provider=step.provider,
            model=step.model,
            status=str(step.status),
            duration_ms=round(duration_ms, 1),
            cost_usd=step.cost_usd,
        )

    # Event types already emitted via imperative hooks above — skip them in
    # on_event so structured_log=True doesn't log the same transition twice.
    _HOOK_DUPES = frozenset(
        {
            "pipeline.started",
            "pipeline.completed",
            "pipeline.failed",
            "step.completed",
            "step.failed",
            "step.progress",  # noisy poll ticks
        }
    )

    def on_event(self, event: StreamEvent) -> None:
        if event.type in self._HOOK_DUPES:
            return
        self._logger.info(event.type, **event.to_dict())

    def on_run_end(self, run_id: str, result: PipelineResult) -> None:
        self._logger.info(
            "pipeline.complete",
            run_id=run_id,
            status=str(result.run.status),
            manifest_hash=result.manifest.canonical_hash,
        )


class OTelTracer(Tracer):
    """OpenTelemetry tracer — creates real spans for runs and steps.

    The run span parents to the caller's current span (if any), and step
    spans parent explicitly to their run span. The run span is never made
    current: the Pipeline emits ``on_run_start`` before its ``try:``, so a
    failure in between would skip ``on_run_end`` and leak an attached context.
    Work outside a step (pre-moderation, sink writes) is therefore not in the
    run's trace. Each step span is made current
    between ``on_step_start`` and ``on_step_end`` (the Pipeline calls both
    from the same frame, thread and task), so the provider's ``StepSpan`` and
    any instrumented HTTP client nest under it. Concurrent runs and steps live
    in separate contextvars contexts and never see each other's spans.

    Requires the ``opentelemetry-api`` package to be installed. If not
    available, degrades silently to a no-op.
    """

    def __init__(self, tracer_name: str = "genblaze") -> None:
        self._tracer = None
        try:
            from opentelemetry import trace

            self._tracer = trace.get_tracer(tracer_name)
        except ImportError:
            _trace_logger.debug("OpenTelemetry not installed — OTelTracer is a no-op")
        self._run_spans: dict[str, Any] = {}
        # step_id -> span, for progress events.
        self._step_spans: dict[str, Any] = {}
        # (run_id, step_index) -> (step_id, start model, context token or None).
        # Keyed by index, not step_id: a fallback model hands on_step_end a
        # Step with a new id.
        self._step_scopes: dict[tuple[str, int], tuple[str, str, Any]] = {}

    def on_run_start(
        self,
        run_id: str,
        name: str | None,
        *,
        tenant_id: str | None = None,
        total_steps: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if self._tracer is None:
            return
        span = self._tracer.start_span(f"pipeline:{name or 'anonymous'}")
        span.set_attribute("genblaze.run_id", run_id)
        if tenant_id:
            span.set_attribute("genblaze.tenant_id", tenant_id)
        if total_steps is not None:
            span.set_attribute("genblaze.total_steps", total_steps)
        self._run_spans[run_id] = span

    def on_step_start(
        self,
        run_id: str,
        step: Step,
        *,
        step_index: int,
        total_steps: int,
    ) -> None:
        if self._tracer is None:
            return
        from opentelemetry import context, trace

        # A repeated start for the same step slot would orphan the earlier
        # span and its token; close it out before overwriting.
        stale = self._step_scopes.pop((run_id, step_index), None)
        if stale is not None:
            stale_id, _, stale_token = stale
            if stale_token is not None:
                context.detach(stale_token)
            stale_span = self._step_spans.pop(stale_id, None)
            if stale_span is not None:
                stale_span.end()

        run_span = self._run_spans.get(run_id)
        # Unknown run (hooks driven outside Pipeline): parent to the current span.
        parent = trace.set_span_in_context(run_span) if run_span is not None else None
        span = self._tracer.start_span(f"step:{step.provider}/{step.model}", context=parent)
        span.set_attribute("genblaze.run_id", run_id)
        span.set_attribute("genblaze.step_id", step.step_id)
        span.set_attribute("genblaze.step_index", step_index)
        span.set_attribute("genblaze.provider", step.provider or "")
        span.set_attribute("genblaze.model", step.model)
        self._step_spans[step.step_id] = span
        # API-only installs yield INVALID_SPAN; attaching it would hide a
        # propagated parent, so only valid spans become current.
        token = None
        if span.get_span_context().is_valid:
            token = context.attach(trace.set_span_in_context(span))
        self._step_scopes[(run_id, step_index)] = (step.step_id, step.model, token)

    def on_event(self, event: StreamEvent) -> None:
        # Attach progress ticks to the current step span as events.
        if not isinstance(event, StepProgressEvent):
            return
        span = self._step_spans.get(event.step_id)
        if span is None:
            return
        attrs: dict[str, Any] = {}
        if event.progress_pct is not None:
            attrs["progress_pct"] = event.progress_pct
        if event.preview_url:
            attrs["preview_url"] = event.preview_url
        span.add_event("progress", attributes=attrs)

    def on_step_end(
        self,
        run_id: str,
        step: Step,
        *,
        duration_ms: float,
        step_index: int,
    ) -> None:
        scope = self._step_scopes.pop((run_id, step_index), None)
        if scope is None:
            return
        step_id, start_model, token = scope
        span = self._step_spans.pop(step_id)
        if token is not None:
            from opentelemetry import context

            # Detach first so the context is restored even if an attribute write fails.
            context.detach(token)
        span.set_attribute("genblaze.duration_ms", duration_ms)
        # The span name carries the requested model; record the one that ran.
        if step.model != start_model:
            span.set_attribute("genblaze.final_model", step.model)
        span.set_attribute("genblaze.status", str(step.status))
        if step.cost_usd is not None:
            span.set_attribute("genblaze.cost_usd", step.cost_usd)
        if step.error:
            try:
                from opentelemetry.trace import StatusCode

                span.set_status(StatusCode.ERROR, step.error)
            except ImportError:  # pragma: no cover
                pass
        span.end()

    def on_run_end(self, run_id: str, result: PipelineResult) -> None:
        span = self._run_spans.pop(run_id, None)
        if span is None:
            return
        span.set_attribute("genblaze.status", str(result.run.status))
        span.set_attribute("genblaze.manifest_hash", result.manifest.canonical_hash)
        span.end()


class CompositeTracer(Tracer):
    """Fan-out tracer — forwards every hook to all wrapped tracers.

    Exceptions from any child tracer are caught and logged; remaining
    tracers continue to receive events. End hooks run in reverse order so
    tracers that attach context (e.g. ``OTelTracer``) detach LIFO.
    """

    def __init__(self, tracers: list[Tracer]) -> None:
        self._tracers = list(tracers)

    def _fanout(self, method: str, *args: Any, reverse: bool = False, **kwargs: Any) -> None:
        for t in reversed(self._tracers) if reverse else self._tracers:
            safe_call(t, method, *args, **kwargs)

    def on_run_start(self, *args: Any, **kwargs: Any) -> None:
        self._fanout("on_run_start", *args, **kwargs)

    def on_step_start(self, *args: Any, **kwargs: Any) -> None:
        self._fanout("on_step_start", *args, **kwargs)

    def on_event(self, *args: Any, **kwargs: Any) -> None:
        self._fanout("on_event", *args, **kwargs)

    def on_step_end(self, *args: Any, **kwargs: Any) -> None:
        self._fanout("on_step_end", *args, reverse=True, **kwargs)

    def on_run_end(self, *args: Any, **kwargs: Any) -> None:
        self._fanout("on_run_end", *args, reverse=True, **kwargs)


def safe_call(tracer: Tracer, method: str, *args: Any, **kwargs: Any) -> None:
    """Invoke a tracer hook and swallow any exception — used by Pipeline.

    Exceptions are logged at WARNING so observability bugs are visible
    without breaking the pipeline.
    """
    try:
        getattr(tracer, method)(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        _trace_logger.warning("Tracer %s.%s failed: %s", type(tracer).__name__, method, exc)
