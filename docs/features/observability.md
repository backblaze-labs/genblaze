---
type: Library
title: Observability
description: Pluggable tracers that send pipeline lifecycle events to logs, OpenTelemetry, LangSmith or a custom backend.
status: stable
stale_after: 2027-05-18T00:00:00Z
owner: "@jeronimodeleon"
---
# Observability

Pluggable tracers surface pipeline lifecycle events to logs, OpenTelemetry, LangSmith, or any custom backend.

## Quickstart

```python
from genblaze_core import Pipeline, LoggingTracer

Pipeline("my-pipe", tracer=LoggingTracer()).step(...).run()
```

Or layered:

```python
from genblaze_core import CompositeTracer, LoggingTracer, OTelTracer

tracer = CompositeTracer([LoggingTracer(), OTelTracer()])
Pipeline("my-pipe", tracer=tracer).step(...).run()
```

## Tracer base class

`Tracer` is a plain base class, not an ABC. Implement any subset of these hooks — defaults are no-ops:

| Hook | When |
|------|------|
| `on_run_start(run_id, name, *, tenant_id, total_steps, metadata)` | Pipeline begins |
| `on_step_start(run_id, step, *, step_index, total_steps)` | Before provider.invoke |
| `on_event(event: StreamEvent)` | Every StreamEvent (including progress ticks). `event` is a discriminated union — branch on `event.type` or `isinstance(event, StepFailedEvent)` to narrow. See [streaming.md](streaming.md). |
| `on_step_end(run_id, step, *, duration_ms, step_index)` | After provider.invoke |
| `on_run_end(run_id, result: PipelineResult)` | Pipeline finishes |

**Safety**: tracer exceptions are caught + logged at WARNING. A broken tracer never breaks a pipeline.

**Lifecycle invariant**: every `on_run_start` is paired with exactly one `on_run_end`, and every `on_step_start` with exactly one `on_step_end` — including on pipeline timeouts, provider exceptions, and `KeyboardInterrupt`. Backends that maintain per-run or per-step state (span handles, remote run IDs) can rely on the end hook firing to release it. A synthetic "aborted" `PipelineResult` is passed to `on_run_end` when the run didn't reach normal completion.

## Built-in backends

- **NoOpTracer** — default; zero cost
- **LoggingTracer(logger=StructuredLogger)** — emits JSON events via the structured logger
- **OTelTracer(tracer_name)** — creates OpenTelemetry spans for run + step boundaries; requires `opentelemetry-api` installed. The run span parents to the caller's current span. Step spans nest under the run span, and the provider's per-invocation span (`<provider>/<model>`, one per model tried; retries share it) nests under its step span. If a fallback model ran, the step span records it as `genblaze.final_model`. Without a caller span, each run (including each `abatch_run` item) is its own trace; under a caller span, `batch_run` and `abatch_run` runs join the caller's trace as sibling subtrees. Work outside a step, such as pre-moderation and sink writes, is not part of the run's trace. Run and step spans come from the `tracer_name` instrumentation scope (default `genblaze`); provider spans always use the `genblaze` scope, so a custom `tracer_name` shows two scopes. With only `opentelemetry-api` installed, no span is made current, so a propagated parent context stays intact.
- **CompositeTracer([...])** — fan-out to multiple tracers, isolates failures

## LangSmith integration

```bash
pip install genblaze-langsmith
```

```python
from genblaze_langsmith import LangSmithTracer
from genblaze_core import Pipeline

tracer = LangSmithTracer(project_name="my-gen-pipeline")
Pipeline("hero", tracer=tracer).step(...).run()
```

Each pipeline run appears as a `chain` run in LangSmith with step-level child runs for provider calls. Prompts, params, asset URLs, and manifest hashes are captured.

## Migration from `structured_log=True`

The legacy flag still works — it resolves to `LoggingTracer` internally. New code should pass an explicit `tracer=` for clarity:

```python
# Old
Pipeline("p", structured_log=True).step(...)
# New
Pipeline("p", tracer=LoggingTracer()).step(...)
```

## Custom tracers

Subclass `Tracer`. Example that exports per-step timing to Prometheus:

```python
from genblaze_core import Tracer
from prometheus_client import Histogram

STEP_DURATION = Histogram("genblaze_step_duration_ms", "Step execution time", ["provider", "model"])

class PrometheusTracer(Tracer):
    def on_step_end(self, run_id, step, *, duration_ms, step_index):
        STEP_DURATION.labels(provider=step.provider, model=step.model).observe(duration_ms)
```

## Internals

- `libs/core/genblaze_core/observability/tracer.py` — `Tracer` base class + built-ins
- `libs/core/genblaze_core/observability/events.py` — `StreamEvent` base + 12 per-variant classes (Pydantic discriminated union)
- `libs/spec/schemas/events/v1/` — authoritative JSON Schemas for every variant; drives `libs/spec/ts/genblaze.d.ts`
- `libs/connectors/langsmith/` — LangSmith backend (separate package)
