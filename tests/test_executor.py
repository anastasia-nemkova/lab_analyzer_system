"""Тесты ограниченного исполнителя JobExecutor: лимиты, очередь, отмена, тайм-аут и остановка"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from lab_analyzer.errors import AnalysisFailure
from lab_analyzer.jobs.executor import JobExecutor
from lab_analyzer.jobs.models import (
    AnalysisJob,
    ExecutorClosedError,
    JobStatus,
    QueueFullError,
)

pytestmark = pytest.mark.anyio


def make_job(idx: int) -> AnalysisJob:
    return AnalysisJob(
        job_id=f"j{idx}",
        submission_id=f"s{idx}",
        submission_hash=f"h{idx}",
        analyzer_id="controlled",
        config_hash="cfg",
        status=JobStatus.PENDING,
        attempt_no=1,
        created_at=datetime.now(UTC),
        requested_by="student-001",
        idempotency_key=f"k{idx}",
    )


TERMINAL_LABELS = {"succeeded", "cancelled:cancelled", "timed_out:timeout"}


class EventRecorder:
    """Фиксирует переходы состояний и сигналит о достижении терминального статуса"""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []
        self.done: dict[str, asyncio.Event] = {}
        self.allow_start = True
        self.fail_on_succeeded = False

    def terminal_event(self, job_id: str) -> asyncio.Event:
        return self.done.setdefault(job_id, asyncio.Event())

    def last_status(self, job_id: str) -> str | None:
        matched = [name for jid, name in self.events if jid == job_id]
        if not matched:
            return None
        for name in reversed(matched):
            if name in TERMINAL_LABELS or name.startswith("failed:"):
                return name
        return matched[-1]

    def _finish(self, job: AnalysisJob, status_label: str) -> None:
        self.events.append((job.job_id, status_label))
        self.terminal_event(job.job_id).set()

    async def on_started(self, job: AnalysisJob) -> bool:
        if not self.allow_start:
            return False
        self.events.append((job.job_id, "started"))
        return True

    async def on_succeeded(self, job: AnalysisJob, result: Any) -> None:
        if self.fail_on_succeeded:
            raise RuntimeError("Ошибка сохранения результата")
        self._finish(job, "succeeded")

    async def on_failed(self, job: AnalysisJob, code: str, message: str) -> None:
        self._finish(job, f"failed:{code}")

    async def on_timed_out(self, job: AnalysisJob, code: str, message: str) -> None:
        self._finish(job, f"timed_out:{code}")

    async def on_cancelled(self, job: AnalysisJob, code: str, message: str) -> None:
        self._finish(job, f"cancelled:{code}")

    async def on_interrupted(self, job: AnalysisJob, code: str, message: str) -> None:
        self._finish(job, f"failed:{code}")

    async def on_idle(self) -> None:
        return None


async def wait_until(predicate: Callable[[], bool], steps: int = 100_000) -> None:
    for _ in range(steps):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("Условие не выполнилось за отведённое число шагов")


def start_executor(
    handler: Callable[[AnalysisJob], Awaitable[Any]],
    recorder: EventRecorder,
    *,
    concurrency: int = 3,
    queue: int = 100,
    timeout: float = 30.0,
) -> JobExecutor:
    executor = JobExecutor(
        handler,
        recorder,
        concurrency_limit=concurrency,
        queue_limit=queue,
        job_timeout=timeout,
    )
    executor.start()
    return executor


def enqueue(executor: JobExecutor, job: AnalysisJob) -> None:
    executor.reserve().commit(job)


async def test_twenty_jobs_respect_concurrency_limit_three() -> None:
    recorder = EventRecorder()
    gates = {f"j{i}": asyncio.Event() for i in range(20)}
    current = peak = 0

    async def handler(job: AnalysisJob) -> None:
        nonlocal current, peak
        current += 1
        peak = max(peak, current)
        try:
            await gates[job.job_id].wait()
        finally:
            current -= 1

    executor = start_executor(handler, recorder, concurrency=3, queue=50)
    for i in range(20):
        enqueue(executor, make_job(i))

    await wait_until(lambda: current == 3)
    assert executor.running_count == 3
    assert executor.pending_count == 17

    for _ in range(30):
        await asyncio.sleep(0)
    assert current == 3

    for i in range(20):
        gates[f"j{i}"].set()
        await recorder.terminal_event(f"j{i}").wait()

    assert peak == 3
    assert current == 0
    assert all(recorder.last_status(f"j{i}") == "succeeded" for i in range(20))
    await executor.stop()


async def test_queue_overflow_is_explicit_and_bounded() -> None:
    recorder = EventRecorder()
    release = asyncio.Event()

    async def handler(job: AnalysisJob) -> None:
        await release.wait()

    executor = start_executor(handler, recorder, concurrency=1, queue=2)
    enqueue(executor, make_job(0))
    await wait_until(lambda: executor.running_count == 1)
    enqueue(executor, make_job(1))
    enqueue(executor, make_job(2))

    for idx in range(3, 40):
        with pytest.raises(QueueFullError):
            executor.reserve()
        assert executor.pending_count == 2, idx

    release.set()
    await recorder.terminal_event("j2").wait()
    assert executor.free_queue_slots == 2
    await executor.stop()


async def test_reservation_commit_and_release() -> None:
    executor = start_executor(lambda _job: asyncio.sleep(0), EventRecorder(), queue=1)
    res = executor.reserve()
    with pytest.raises(QueueFullError):
        executor.reserve()
    res.release()
    res.release()

    res2 = executor.reserve()
    res2.commit(make_job(1))
    with pytest.raises(RuntimeError):
        res2.commit(make_job(2))
    await executor.stop()


async def test_cancel_pending_job_before_start_frees_slot() -> None:
    recorder = EventRecorder()
    release = asyncio.Event()
    executed: list[str] = []

    async def handler(job: AnalysisJob) -> None:
        executed.append(job.job_id)
        await release.wait()

    executor = start_executor(handler, recorder, concurrency=1, queue=1)
    enqueue(executor, make_job(0))
    await wait_until(lambda: executor.running_count == 1)
    enqueue(executor, make_job(1))
    with pytest.raises(QueueFullError):
        executor.reserve()

    assert executor.cancel_pending("j1") is True
    assert executor.cancel_pending("j1") is False

    enqueue(executor, make_job(2))
    release.set()
    await recorder.terminal_event("j2").wait()
    assert executed == ["j0", "j2"]
    assert recorder.last_status("j0") == "succeeded"
    assert recorder.last_status("j2") == "succeeded"
    await executor.stop()


async def test_cancel_running_job_propagates_cancelled_error_and_keeps_worker() -> None:
    recorder = EventRecorder()
    started_first = asyncio.Event()
    saw_cancelled = False

    async def handler(job: AnalysisJob) -> None:
        nonlocal saw_cancelled
        if job.job_id == "j1":
            return
        started_first.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            saw_cancelled = True
            raise

    executor = start_executor(handler, recorder, concurrency=1)
    enqueue(executor, make_job(0))
    await started_first.wait()
    enqueue(executor, make_job(1))

    assert await executor.cancel_running("j0") is True
    assert saw_cancelled is True
    assert recorder.last_status("j0") == "cancelled:cancelled"
    await recorder.terminal_event("j1").wait()
    assert recorder.last_status("j1") == "succeeded"
    assert await executor.cancel_running("j0") is False
    await executor.stop()


async def test_cancel_while_starting_is_honoured() -> None:
    recorder = EventRecorder()
    release_start = asyncio.Event()
    orig_on_started = recorder.on_started
    executed: list[str] = []

    async def delayed_on_started(job: AnalysisJob) -> bool:
        try:
            await release_start.wait()
        except asyncio.CancelledError:
            raise
        return await orig_on_started(job)

    recorder.on_started = delayed_on_started  # type: ignore[method-assign]

    async def handler(job: AnalysisJob) -> None:
        executed.append(job.job_id)

    executor = start_executor(handler, recorder, concurrency=1)
    enqueue(executor, make_job(0))
    await wait_until(lambda: executor.running_count == 1)

    cancel_task = asyncio.create_task(executor.cancel_running("j0"))
    await asyncio.sleep(0)
    await cancel_task

    assert executed == []
    assert recorder.last_status("j0") == "cancelled:cancelled"
    await executor.stop()


async def test_timeout_marks_job_timed_out_and_continues() -> None:
    recorder = EventRecorder()

    async def handler(job: AnalysisJob) -> None:
        if job.job_id == "j0":
            await asyncio.Event().wait()

    executor = start_executor(handler, recorder, concurrency=1, timeout=0.05)
    enqueue(executor, make_job(0))
    enqueue(executor, make_job(1))

    await recorder.terminal_event("j0").wait()
    await recorder.terminal_event("j1").wait()

    assert recorder.last_status("j0") == "timed_out:timeout"
    assert recorder.last_status("j1") == "succeeded"
    await executor.stop()


async def test_collect_errors_isolates_failure_and_preserves_other_results() -> None:
    recorder = EventRecorder()

    async def handler(job: AnalysisJob) -> str:
        if job.job_id == "j1":
            raise AnalysisFailure("сбой анализатора")
        if job.job_id == "j3":
            raise RuntimeError("неожиданное исключение")
        return f"ok-{job.job_id}"

    executor = start_executor(handler, recorder, concurrency=2)
    for i in range(5):
        enqueue(executor, make_job(i))
    for i in range(5):
        await recorder.terminal_event(f"j{i}").wait()

    statuses = [recorder.last_status(f"j{i}") for i in range(5)]
    assert statuses == [
        "succeeded",
        "failed:analysis_failed",
        "succeeded",
        "failed:internal_error",
        "succeeded",
    ]
    await executor.stop()


async def test_on_started_false_skips_handler() -> None:
    recorder = EventRecorder()
    recorder.allow_start = False
    executed: list[str] = []

    async def handler(job: AnalysisJob) -> None:
        executed.append(job.job_id)

    executor = start_executor(handler, recorder)
    enqueue(executor, make_job(0))
    await wait_until(lambda: executor.pending_count == 0)
    await asyncio.sleep(0)
    assert executed == []
    assert recorder.events == []
    await executor.stop()


async def test_stop_leaves_no_unmanaged_tasks() -> None:
    recorder = EventRecorder()

    async def handler(job: AnalysisJob) -> None:
        await asyncio.Event().wait()

    executor = start_executor(handler, recorder, concurrency=2, queue=10)
    for i in range(5):
        enqueue(executor, make_job(i))
    await wait_until(lambda: executor.running_count == 2)

    await executor.stop()
    assert executor.closed is True
    assert executor.running_count == 0
    assert executor.pending_count == 0
    assert {recorder.last_status("j0"), recorder.last_status("j1")} == {
        "failed:interrupted",
    }
    assert recorder.last_status("j2") is None
    assert [t for t in asyncio.all_tasks() if t.get_name().startswith("job-")] == []
    with pytest.raises(ExecutorClosedError):
        executor.reserve()


async def test_worker_cancellation_propagates() -> None:
    recorder = EventRecorder()

    async def handler(job: AnalysisJob) -> None:
        await asyncio.Event().wait()

    executor = start_executor(handler, recorder, concurrency=1)
    enqueue(executor, make_job(0))
    await wait_until(lambda: executor.running_count == 1)

    worker = next(iter(executor._workers))
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    assert recorder.last_status("j0") in {"failed:interrupted", "cancelled:cancelled"}
    await executor.stop()


@pytest.mark.parametrize("params", [(0, 1, 1.0), (1, 0, 1.0), (1, 1, 0.0)])
def test_invalid_executor_parameters(params: tuple[int, int, float]) -> None:
    with pytest.raises(ValueError):
        JobExecutor(
            lambda _job: asyncio.sleep(0),
            EventRecorder(),
            concurrency_limit=params[0],
            queue_limit=params[1],
            job_timeout=params[2],
        )


async def test_on_idle_triggered_after_completion() -> None:
    recorder = EventRecorder()
    idle_called = asyncio.Event()

    async def tracked_idle() -> None:
        idle_called.set()

    recorder.on_idle = tracked_idle  # type: ignore[method-assign]
    executor = start_executor(lambda _job: asyncio.sleep(0), recorder, concurrency=1)
    enqueue(executor, make_job(0))
    await recorder.terminal_event("j0").wait()
    await asyncio.wait_for(idle_called.wait(), timeout=2.0)
    await executor.stop()