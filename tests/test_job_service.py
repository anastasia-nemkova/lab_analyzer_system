"""Интеграционные тесты сервисного слоя JobService и тестовых адаптеров"""

import asyncio

import pytest

from lab_analyzer.jobs.adapters import (
    BoomAnalyzer,
    BusyAnalyzer,
    ControlledAnalyzer,
    SleepAnalyzer,
)
from lab_analyzer.jobs.models import (
    ERROR_ANALYSIS,
    ERROR_TIMEOUT,
    JobStatus,
    QueueFullError,
    UnknownAnalyzerError,
)
from lab_analyzer.jobs.registries import extended_registry
from tests.conftest import ServiceFactory, controlled_started, make_submission, registry_with

pytestmark = pytest.mark.anyio


async def test_submit_poll_and_report_succeeds(make_service: ServiceFactory) -> None:
    service = await make_service()
    sub = make_submission("sub-ok")
    sub_hash = await service.register_submission(sub)

    started = await service.submit_job("sub-ok", "length")
    job = started.job
    assert job.submission_id == "sub-ok"
    assert job.submission_hash == sub_hash
    assert job.analyzer_id == "length"
    assert job.config_hash
    assert job.attempt_no == 1
    assert job.created_at is not None

    finished = await service.wait_for_terminal(job.job_id, timeout=10.0)
    assert finished.status is JobStatus.SUCCEEDED
    assert finished.started_at is not None
    assert finished.finished_at is not None
    assert finished.finished_at >= finished.started_at

    polled = await service.poll_job(job.job_id)
    assert polled is not None and polled.status is JobStatus.SUCCEEDED

    report = await service.get_report(job.job_id)
    assert report is not None
    assert report.submission_id == "sub-ok"


async def test_twenty_jobs_with_limit_three_and_all_results_saved(
    make_service: ServiceFactory,
) -> None:
    analyzer = ControlledAnalyzer("controlled", mode="delay", hang_cap=5.0)
    service = await make_service(registry_with(analyzer), concurrency=3, queue=50)

    job_ids: list[str] = []
    for i in range(20):
        sid = f"sub-{i:02d}"
        await service.register_submission(make_submission(sid))
        res = await service.submit_job(sid, "controlled")
        job_ids.append(res.job.job_id)

    for _ in range(3):
        await asyncio.to_thread(analyzer.entered.acquire, True, 5.0)

    assert analyzer.current_concurrency == 3
    assert service.executor.running_count == 3
    assert service.executor.pending_count == 17

    analyzer.open_gate()
    results = [await service.wait_for_terminal(jid, timeout=10.0) for jid in job_ids]

    assert analyzer.peak_concurrency == 3
    assert controlled_started(analyzer) == 20
    assert all(item.status is JobStatus.SUCCEEDED for item in results)
    for jid in job_ids:
        assert await service.get_report(jid) is not None


async def test_queue_overflow_rejects_and_keeps_original_submission(
    make_service: ServiceFactory,
) -> None:
    analyzer = ControlledAnalyzer("controlled", mode="delay", hang_cap=5.0)
    service = await make_service(registry_with(analyzer), concurrency=1, queue=2)

    for i in range(4):
        await service.register_submission(make_submission(f"s-{i}", text=f"версия-{i}"))

    j0 = (await service.submit_job("s-0", "controlled")).job
    await asyncio.to_thread(analyzer.entered.acquire, True, 5.0)
    j1 = (await service.submit_job("s-1", "controlled")).job
    j2 = (await service.submit_job("s-2", "controlled")).job

    with pytest.raises(QueueFullError):
        await service.submit_job("s-3", "controlled")

    stored_s3 = service.get_submission("s-3")
    assert stored_s3 is not None
    assert stored_s3.text == "версия-3"

    analyzer.open_gate()
    await service.wait_for_terminal(j0.job_id, timeout=10.0)
    await service.wait_for_terminal(j1.job_id, timeout=10.0)
    await service.wait_for_terminal(j2.job_id, timeout=10.0)

    accepted = await service.submit_job("s-3", "controlled")
    done = await service.wait_for_terminal(accepted.job.job_id, timeout=10.0)
    assert done.status is JobStatus.SUCCEEDED


async def test_cancel_pending_and_running_job(make_service: ServiceFactory) -> None:
    analyzer = ControlledAnalyzer("controlled", mode="hang", hang_cap=5.0)
    service = await make_service(registry_with(analyzer), concurrency=1, queue=10)

    await service.register_submission(make_submission("s-run"))
    await service.register_submission(make_submission("s-wait"))

    running_job = (await service.submit_job("s-run", "controlled")).job
    await asyncio.to_thread(analyzer.entered.acquire, True, 5.0)
    pending_job = (await service.submit_job("s-wait", "controlled")).job

    cancelled_pending = await service.cancel_job(pending_job.job_id)
    assert cancelled_pending is not None
    assert cancelled_pending.status is JobStatus.CANCELLED
    assert cancelled_pending.finished_at is not None

    cancelled_running = await service.cancel_job(running_job.job_id)
    assert cancelled_running is not None
    assert cancelled_running.status is JobStatus.CANCELLED
    assert cancelled_running.finished_at is not None
    assert await service.get_report(running_job.job_id) is None

    analyzer.release_hung()


async def test_job_timeout_sets_timed_out(make_service: ServiceFactory) -> None:
    analyzer = ControlledAnalyzer("controlled", mode="hang", hang_cap=5.0)
    service = await make_service(registry_with(analyzer), concurrency=1, timeout=0.1)

    await service.register_submission(make_submission("s-timeout"))
    job = (await service.submit_job("s-timeout", "controlled")).job
    done = await service.wait_for_terminal(job.job_id, timeout=10.0)

    assert done.status is JobStatus.TIMED_OUT
    assert done.error_code == ERROR_TIMEOUT
    assert await service.get_report(job.job_id) is None
    analyzer.release_hung()


async def test_one_failure_does_not_lose_other_results_and_increments_attempt(
    make_service: ServiceFactory,
) -> None:
    reg = extended_registry()

    service = await make_service(reg, concurrency=3)
    await service.register_submission(make_submission("s-err", text="x"))
    await service.register_submission(make_submission("s-sleep", text="0.02"))
    await service.register_submission(make_submission("s-busy", text="5000"))

    j_err = (await service.submit_job("s-err", "boom")).job
    j_sleep = (await service.submit_job("s-sleep", "sleep")).job
    j_busy = (await service.submit_job("s-busy", "busy")).job

    d_err = await service.wait_for_terminal(j_err.job_id, timeout=10.0)
    d_sleep = await service.wait_for_terminal(j_sleep.job_id, timeout=10.0)
    d_busy = await service.wait_for_terminal(j_busy.job_id, timeout=10.0)

    assert d_err.status is JobStatus.FAILED
    assert d_err.error_code == ERROR_ANALYSIS
    assert d_sleep.status is JobStatus.SUCCEEDED
    assert d_busy.status is JobStatus.SUCCEEDED
    assert await service.get_report(j_sleep.job_id) is not None
    assert await service.get_report(j_busy.job_id) is not None

    retry_job = (await service.submit_job("s-err", "boom")).job
    assert retry_job.attempt_no == 2
    d_retry = await service.wait_for_terminal(retry_job.job_id, timeout=10.0)
    assert d_retry.status is JobStatus.FAILED


async def test_unknown_analyzer_raises(make_service: ServiceFactory) -> None:
    service = await make_service()
    await service.register_submission(make_submission("s-1"))
    with pytest.raises(UnknownAnalyzerError):
        await service.submit_job("s-1", "nonexistent-analyzer")