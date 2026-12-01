"""StepSpan — lightweight timing context manager for steps.

Optionally bridges to OpenTelemetry when the ``opentelemetry`` package is installed.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any


@dataclass
class StepSpan:
    """Captures timing and metadata for a step execution."""

    name: str
    run_id: str | None = None
    step_id: str | None = None
    retries: int = 0
    cost: float | None = None
    start_time: float = 0.0
    end_time: float = 0.0
    attributes: dict[str, Any] = field(default_factory=dict)
    _otel_span: Any = field(default=None, repr=False)
    _otel_token: Any = field(default=None, repr=False)

    def __enter__(self) -> StepSpan:
        self.start_time = time.monotonic()
        # Start an OTel span if the SDK is available (soft dependency). It
        # parents to the current span (the Pipeline's step span).
        try:
            from opentelemetry import trace

            tracer = trace.get_tracer("genblaze")
            self._otel_span = tracer.start_span(self.name)
            self._attach_otel_context()
            if self.step_id:
                self._set_otel_attribute("genblaze.step_id", self.step_id)
            if self.run_id:
                self._set_otel_attribute("genblaze.run_id", self.run_id)
            for key, value in self.attributes.items():
                self._set_otel_attribute(key, value)
        except ImportError:
            pass
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.end_time = time.monotonic()
        # End the OTel span with final attributes
        if self._otel_span is not None:
            try:
                self._set_otel_attribute("genblaze.duration_ms", self.duration_ms)
                self._set_otel_attribute("genblaze.retries", self.retries)
                if self.cost is not None:
                    self._set_otel_attribute("genblaze.cost_usd", self.cost)
                # Safety net for attributes populated before the OTel span
                # existed, or mutated directly by callers that already hold
                # the span object. set_attribute() remains write-through.
                for key, value in self.attributes.items():
                    self._set_otel_attribute(key, value)
                # Record exception if one occurred
                if exc_val is not None:
                    try:
                        self._otel_span.record_exception(exc_val)
                        from opentelemetry.trace import StatusCode

                        self._otel_span.set_status(StatusCode.ERROR, str(exc_val))
                    except Exception:  # noqa: S110
                        pass
            except Exception:  # noqa: S110
                pass
            finally:
                try:
                    self._otel_span.end()
                except Exception:  # noqa: S110
                    pass
                self._detach_otel_context()

    @property
    def duration_ms(self) -> float:
        return (self.end_time - self.start_time) * 1000

    def set_attribute(self, key: str, value: Any) -> None:
        """Record a span attribute locally and on the active OTel span."""
        self.attributes[key] = value
        self._set_otel_attribute(key, value)

    def _attach_otel_context(self) -> None:
        """Make the span current so HTTP-client spans nest under it.

        ``with`` keeps attach and detach in the same contextvars context, so
        concurrent steps never see each other's span. Best-effort: tracing
        must not break execution.
        """
        try:
            from opentelemetry import context, trace

            # API-only installs return INVALID_SPAN; attaching it would hide a
            # propagated (e.g. traceparent) parent, so leave the context alone.
            if not self._otel_span.get_span_context().is_valid:
                return
            self._otel_token = context.attach(trace.set_span_in_context(self._otel_span))
        except Exception:  # noqa: S110
            pass

    def _detach_otel_context(self) -> None:
        if self._otel_token is None:
            return
        try:
            from opentelemetry import context

            context.detach(self._otel_token)
        except Exception:  # noqa: S110
            pass
        self._otel_token = None

    def _set_otel_attribute(self, key: str, value: Any) -> None:
        """Best-effort OTel attribute write; tracing must not break execution."""
        if self._otel_span is not None:
            try:
                self._otel_span.set_attribute(key, value)
            except Exception:  # noqa: S110
                pass
