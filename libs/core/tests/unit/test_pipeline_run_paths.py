"""Characterization tests for Pipeline.run()/arun() branches and
ModelRegistry.prepare_payload stages that had no direct coverage.

They pin current behavior so the complexity refactor (#26) stays
behavior-preserving: spinner lifecycle, arun's inline config and on_retry
splice, the concurrent fail_fast=False gather path, the concurrent
pipeline_timeout, and coercer failures.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from genblaze_core.exceptions import PipelineTimeoutError, ProviderError
from genblaze_core.models.asset import Asset
from genblaze_core.models.enums import ProviderErrorCode, RunStatus, StepStatus
from genblaze_core.models.step import Step
from genblaze_core.pipeline import Pipeline
from genblaze_core.pipeline.result import StepCompleteEvent
from genblaze_core.providers.base import BaseProvider
from genblaze_core.providers.model_registry import ModelRegistry, ModelSpec
from genblaze_core.runnable.config import RunnableConfig


class _OK(BaseProvider):
    name = "ok"

    def __init__(self) -> None:
        super().__init__()
        self.configs: list[RunnableConfig | None] = []

    def submit(self, step: Step, config: RunnableConfig | None = None) -> Any:
        self.configs.append(config)
        return "pred"

    def poll(self, prediction_id: Any, config: RunnableConfig | None = None) -> bool:
        return True

    def fetch_output(self, prediction_id: Any, step: Step) -> Step:
        step.assets.append(
            Asset(url="https://x.test/a.png", media_type="image/png", sha256="1" * 64)
        )
        return step


class _Fail(_OK):
    name = "fail"

    def submit(self, step: Step, config: RunnableConfig | None = None) -> Any:
        raise ValueError("bad input")


class _Flaky(_OK):
    """poll() raises a retryable 503 once, then succeeds; no retry sleep."""

    name = "flaky"

    def __init__(self) -> None:
        super().__init__()
        self._polls = 0

    def _retry_delay(self, exc: Exception, attempt: int) -> float:
        return 0.0

    def poll(self, prediction_id: Any, config: RunnableConfig | None = None) -> bool:
        self._polls += 1
        if self._polls == 1:
            raise RuntimeError("503 server temporarily unavailable")
        return True


class _SlowAsync(_OK):
    name = "slow-async"

    async def ainvoke(self, step: Step, config: RunnableConfig | None = None) -> Step:
        await asyncio.sleep(5)
        return step


class _FakeSpinner:
    """Records the calls Pipeline makes on its spinner."""

    instances: list[_FakeSpinner] = []

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        _FakeSpinner.instances.append(self)

    def start(self) -> None:
        self.calls.append(("start", None))

    def stop(self) -> None:
        self.calls.append(("stop", None))

    def step_starting(self, provider: str, model: str, **kw: Any) -> None:
        self.calls.append(("step_starting", kw["step_index"]))

    def step_done(self, ok: bool) -> None:
        self.calls.append(("step_done", ok))

    def __call__(self, event: Any) -> None:
        pass


@pytest.fixture
def fake_spinner(monkeypatch: pytest.MonkeyPatch) -> type[_FakeSpinner]:
    _FakeSpinner.instances = []
    monkeypatch.setattr("genblaze_core.pipeline.pipeline.Spinner", _FakeSpinner)
    return _FakeSpinner


_EXPECTED_SPINNER_CALLS = [
    ("start", None),
    ("step_starting", 0),
    ("step_done", True),
    ("step_starting", 1),
    ("step_done", False),
    ("stop", None),
]


# --- spinner lifecycle --------------------------------------------------------


def test_run_progress_true_drives_spinner_and_stops_on_failure(fake_spinner) -> None:
    pipe = Pipeline("t").step(_OK(), model="m", prompt="a").step(_Fail(), model="m", prompt="b")
    result = pipe.run(progress=True, raise_on_failure=False)

    assert result.run.status == RunStatus.FAILED
    (spinner,) = fake_spinner.instances
    assert spinner.calls == _EXPECTED_SPINNER_CALLS


async def test_arun_sequential_progress_true_drives_spinner(fake_spinner) -> None:
    pipe = (
        Pipeline("t", chain=True)
        .step(_OK(), model="m", prompt="a")
        .step(_Fail(), model="m", prompt="b")
    )
    await pipe.arun(progress=True, raise_on_failure=False)

    (spinner,) = fake_spinner.instances
    assert spinner.calls == _EXPECTED_SPINNER_CALLS


async def test_arun_concurrent_never_starts_spinner(fake_spinner) -> None:
    pipe = Pipeline("t").step(_OK(), model="m", prompt="a").step(_OK(), model="m", prompt="b")
    await pipe.arun(progress=True, raise_on_failure=False)

    assert fake_spinner.instances == []


# --- arun config resolution ---------------------------------------------------


async def test_arun_inline_timeout_and_retries_build_config() -> None:
    provider = _OK()
    await (
        Pipeline("t")
        .step(provider, model="m", prompt="a")
        .arun(timeout=7, max_retries=2, raise_on_failure=False)
    )

    (config,) = provider.configs
    assert config is not None
    assert config["timeout"] == 7
    assert config["max_retries"] == 2


async def test_arun_on_retry_callback_fires() -> None:
    events: list[Any] = []
    result = (
        await Pipeline("t")
        .step(_Flaky(), model="m", prompt="a")
        .arun(on_retry=events.append, raise_on_failure=False)
    )

    assert result.run.status == RunStatus.COMPLETED
    assert [e.type for e in events] == ["step.retried"]


# --- concurrent gather path (fail_fast=False) --------------------------------


async def test_arun_concurrent_no_fail_fast_runs_every_step_in_order() -> None:
    completed: list[StepCompleteEvent] = []
    pipe = (
        Pipeline("t", max_concurrency=1)
        .step(_Fail(), model="m", prompt="a")
        .step(_OK(), model="m", prompt="b")
        .step(_OK(), model="m", prompt="c")
    )
    result = await pipe.arun(
        fail_fast=False, raise_on_failure=False, on_step_complete=completed.append
    )

    assert [s.status for s in result.run.steps] == [
        StepStatus.FAILED,
        StepStatus.SUCCEEDED,
        StepStatus.SUCCEEDED,
    ]
    assert [s.prompt for s in result.run.steps] == ["a", "b", "c"]
    assert [e.step_index for e in completed] == [0, 1, 2]
    assert all(e.total_steps == 3 for e in completed)


async def test_arun_concurrent_no_fail_fast_without_limit() -> None:
    pipe = Pipeline("t").step(_OK(), model="m", prompt="a").step(_OK(), model="m", prompt="b")
    result = await pipe.arun(fail_fast=False, raise_on_failure=False)

    assert [s.status for s in result.run.steps] == [StepStatus.SUCCEEDED] * 2


# --- concurrent pipeline_timeout ---------------------------------------------


@pytest.mark.parametrize("fail_fast", [True, False])
async def test_arun_concurrent_pipeline_timeout_aborts_inflight_steps(fail_fast: bool) -> None:
    pipe = (
        Pipeline("t")
        .step(_SlowAsync(), model="m", prompt="a")
        .step(_SlowAsync(), model="m", prompt="b")
    )
    with pytest.raises(PipelineTimeoutError, match=r"Pipeline timeout exceeded after .*0\.05s"):
        await pipe.arun(pipeline_timeout=0.05, fail_fast=fail_fast, raise_on_failure=False)


async def test_arun_concurrent_pipeline_timeout_within_limit() -> None:
    pipe = Pipeline("t").step(_OK(), model="m", prompt="a").step(_OK(), model="m", prompt="b")
    result = await pipe.arun(pipeline_timeout=10.0, raise_on_failure=False)

    assert result.run.status == RunStatus.COMPLETED


# --- prepare_payload coercer stage -------------------------------------------


def _coerce_int(value: Any) -> int:
    return int(value)


def test_prepare_payload_coercer_failure_is_invalid_input() -> None:
    reg = ModelRegistry()
    reg.register(ModelSpec(model_id="m", param_coercers={"steps": _coerce_int}))
    step = Step(provider="p", model="m", params={"steps": "many"})

    with pytest.raises(ProviderError, match="Failed to coerce 'steps'") as exc_info:
        reg.prepare_payload(step)
    assert exc_info.value.error_code == ProviderErrorCode.INVALID_INPUT
    assert isinstance(exc_info.value.__cause__, ValueError)


def test_prepare_payload_coercer_converts_present_keys_only() -> None:
    reg = ModelRegistry()
    reg.register(ModelSpec(model_id="m", param_coercers={"steps": _coerce_int, "n": _coerce_int}))
    step = Step(provider="p", model="m", params={"steps": "4"})

    assert reg.prepare_payload(step) == {"steps": 4}


# --- event ordering and #85 ---------------------------------------------------


def _collect_events(pipe: Pipeline, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every stream event type the pipeline emits, in order."""
    types: list[str] = []
    emit = pipe._emit_event

    def _record(event: Any) -> None:
        types.append(event.type)
        emit(event)

    monkeypatch.setattr(pipe, "_emit_event", _record)
    return types


async def test_arun_concurrent_pipeline_timeout_zero_announces_no_step(monkeypatch) -> None:
    pipe = Pipeline("t").step(_OK(), model="m", prompt="a").step(_OK(), model="m", prompt="b")
    types = _collect_events(pipe, monkeypatch)

    with pytest.raises(PipelineTimeoutError):
        await pipe.arun(pipeline_timeout=0, raise_on_failure=False)

    assert "step.started" not in types  # #85
    assert types[0] == "pipeline.started"
    assert types[-1] == "pipeline.failed"


def test_run_emits_run_start_before_serial_queued(monkeypatch) -> None:
    pipe = Pipeline("t").step(_OK(), model="m", prompt="a").step(_OK(), model="m", prompt="b")
    types = _collect_events(pipe, monkeypatch)

    pipe.run(raise_on_failure=False)

    assert types[:3] == ["pipeline.started", "step.queued", "step.started"]


def test_run_queued_emit_error_still_ends_run_and_stops_spinner(fake_spinner, monkeypatch) -> None:
    """Serial step.queued emission sits inside run()'s try (parity with arun):
    an emitter error still reports the run FAILED and stops the spinner."""
    pipe = Pipeline("t").step(_OK(), model="m", prompt="a").step(_OK(), model="m", prompt="b")
    types = _collect_events(pipe, monkeypatch)

    def _boom(**kwargs: Any) -> None:
        raise RuntimeError("emitter down")

    monkeypatch.setattr(pipe, "_emit_step_queued", _boom)
    with pytest.raises(RuntimeError, match="emitter down"):
        pipe.run(progress=True, raise_on_failure=False)

    assert types[-1] == "pipeline.failed"
    (spinner,) = fake_spinner.instances
    assert spinner.calls[-1] == ("stop", None)


# --- clock lookups happen per run, not at import --------------------------------


@pytest.mark.parametrize("use_async", [False, True])
def test_run_started_at_reads_patched_clock(use_async: bool, monkeypatch) -> None:
    """Run.started_at comes from time.time() at call time, so patching the
    clock (freezegun, unittest.mock) still controls it."""
    from datetime import UTC, datetime

    frozen = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: frozen)
    pipe = Pipeline("t").step(_OK(), model="m", prompt="a")
    if use_async:
        result = asyncio.run(pipe.arun(raise_on_failure=False))
    else:
        result = pipe.run(raise_on_failure=False)

    assert result.run.started_at == datetime.fromtimestamp(frozen, tz=UTC)


# --- concurrency queueing, pre-launch timeout, mid-loop abort -----------------


async def test_arun_gather_path_queues_on_concurrency_limit(monkeypatch) -> None:
    pipe = Pipeline("t", max_concurrency=1)
    for prompt in ("a", "b", "c"):
        pipe.step(_OK(), model="m", prompt=prompt)
    reasons: list[str] = []
    emit = pipe._emit_event

    def _record(event: Any) -> None:
        if event.type == "step.queued":
            reasons.append(event.reason)
        emit(event)

    monkeypatch.setattr(pipe, "_emit_event", _record)
    await pipe.arun(fail_fast=False, raise_on_failure=False)

    # Steps 2 and 3 find the semaphore held by step 1 when they start.
    assert reasons == ["concurrency_limit", "concurrency_limit"]


@pytest.mark.parametrize("fail_fast", [True, False])
async def test_arun_concurrent_budget_spent_before_launch(fail_fast: bool, monkeypatch) -> None:
    """Budget gone between the pre-announce check and the launch: raise
    without leaking the never-started fail-fast coroutine or gather tasks."""
    pipe = Pipeline("t").step(_OK(), model="m", prompt="a").step(_OK(), model="m", prompt="b")
    monkeypatch.setattr(pipe, "_check_pipeline_timeout", lambda *_: None)
    started: list[str] = []
    gathers: list[Any] = []
    real_execute, real_gather = pipe._execute_step_async, pipe._gather_fail_fast

    async def _spy_execute(ps: Any, step: Step, *args: Any) -> Step:
        started.append(step.step_id)
        return await real_execute(ps, step, *args)

    def _spy_gather(*args: Any, **kwargs: Any) -> Any:
        gathers.append(real_gather(*args, **kwargs))
        return gathers[-1]

    monkeypatch.setattr(pipe, "_execute_step_async", _spy_execute)
    monkeypatch.setattr(pipe, "_gather_fail_fast", _spy_gather)

    with pytest.raises(PipelineTimeoutError, match="before concurrent launch"):
        await pipe.arun(pipeline_timeout=0, fail_fast=fail_fast, raise_on_failure=False)
    await asyncio.sleep(0.01)  # let any orphaned gather children run

    assert started == []
    assert all(coro.cr_frame is None for coro in gathers)  # closed, not dangling


class _Sleepy(_OK):
    name = "sleepy"

    def submit(self, step: Step, config: RunnableConfig | None = None) -> Any:
        import time

        time.sleep(0.06)
        return super().submit(step, config)


def test_run_mid_loop_timeout_stops_spinner(fake_spinner) -> None:
    pipe = Pipeline("t").step(_Sleepy(), model="m", prompt="a").step(_OK(), model="m", prompt="b")

    with pytest.raises(PipelineTimeoutError):
        pipe.run(progress=True, pipeline_timeout=0.05, raise_on_failure=False)

    (spinner,) = fake_spinner.instances
    assert spinner.calls == [
        ("start", None),
        ("step_starting", 0),
        ("step_done", True),
        ("stop", None),
    ]
