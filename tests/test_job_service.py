"""Сервис заданий на SQLite и PostgreSQL: идемпотентность, транзакции, отмена, рестарт."""

import asyncio
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from lab_analyzer.errors import SubmissionError
from lab_analyzer.jobs.adapters import ControlledAnalyzer
from lab_analyzer.jobs.models import (
    ERROR_INTERRUPTED,
    AnalysisJob,
    IdempotencyConflictError,
    JobInProgressError,
    JobStatus,
    QueueFullError,
    UnknownAnalyzerError,
)
from lab_analyzer.jobs.registries import extended_registry
from lab_analyzer.jobs.service import JobService
from lab_analyzer.parsing import parse_submission
from lab_analyzer.storage.database import make_sessions
from lab_analyzer.storage.stores import JobStore, ReportStore, now
from lab_analyzer.storage.tables import JobRow, ReportRow, SubmissionRow
from tests.conftest import ServiceFactory, controlled_started, make_submission, raw, registry_with

pytestmark = pytest.mark.anyio
USER = "student-001"


async def add_submissions(service: JobService, count: int = 1, prefix: str = "s") -> list[Any]:
    rows = []
    for i in range(count):
        await service.accept_submission(parse_submission(raw(f"{prefix}{i}")))
        rows.append(await service.get_submission(f"{prefix}{i}"))
    return rows


async def count(engine: AsyncEngine, table: type) -> int:
    async with make_sessions(engine)() as session:
        return (await session.execute(select(func.count()).select_from(table))).scalar_one()


async def test_submission_accepted_duplicate_conflict_and_immutable(
    make_service: ServiceFactory, engine: AsyncEngine
) -> None:
    service = await make_service()
    first = await service.accept_submission(parse_submission(raw("s0")))
    again = await service.accept_submission(parse_submission(raw("s0")))
    assert (first.status, again.status) == ("accepted", "duplicate")
    assert first.content_hash == again.content_hash
    with pytest.raises(SubmissionError) as caught:
        await service.accept_submission(parse_submission(raw("s0", code="x = 1\n")))
    assert caught.value.code == "conflict"
    row = await service.get_submission("s0")
    assert row is not None and row.code != "x = 1\n"
    assert await count(engine, SubmissionRow) == 1


async def test_job_succeeds_and_report_is_stored(make_service: ServiceFactory) -> None:
    service = await make_service()
    sub = make_submission("sub-ok")
    sub_hash = await service.register_submission(sub)

    started = await service.submit_job("sub-ok", "length", requested_by=USER, idempotency_key="k1")
    job = started.job
    assert job.submission_id == "sub-ok"
    assert job.submission_hash == sub_hash
    assert job.analyzer_id == "length"
    assert job.config_hash
    assert job.attempt_no == 1
    assert job.created_at is not None

    done = await service.wait_finished(job.job_id, timeout=10)
    assert done.status is JobStatus.SUCCEEDED
    assert done.started_at and done.finished_at and done.error_code is None
    assert done.submission_hash == sub_hash and done.attempt_no == 1
    reports = await service.reports("sub-ok")
    assert [r.analyzer_id for r in reports] == ["length"]
    assert reports[0].payload["submission_hash"] == sub_hash


async def test_idempotent_replay_returns_same_job_and_runs_once(
    make_service: ServiceFactory,
) -> None:
    analyzer = ControlledAnalyzer()
    service = await make_service(registry_with(analyzer))
    (row,) = await add_submissions(service)
    first = await service.start_analysis(row, "controlled", USER, "k1")
    second = await service.start_analysis(row, "controlled", USER, "k1")
    assert second.job.job_id == first.job.job_id and not second.created
    await service.wait_finished(first.job.job_id, timeout=10)
    third = await service.start_analysis(row, "controlled", USER, "k1")
    assert third.job.status is JobStatus.SUCCEEDED and not third.created
    assert controlled_started(analyzer) == 1


async def test_same_key_with_other_payload_conflicts(make_service: ServiceFactory) -> None:
    service = await make_service()
    first, second = await add_submissions(service, 2)
    job = await service.start_analysis(first, "length", USER, "k1")
    with pytest.raises(IdempotencyConflictError):
        await service.start_analysis(first, "template", USER, "k1")
    with pytest.raises(IdempotencyConflictError):
        await service.start_analysis(second, "length", USER, "k1")
    other = await service.start_analysis(first, "template", "teacher-1", "k1")
    assert other.created and other.job.job_id != job.job.job_id


async def test_unknown_analyzer(make_service: ServiceFactory) -> None:
    service = await make_service()
    (row,) = await add_submissions(service)
    with pytest.raises(UnknownAnalyzerError):
        await service.start_analysis(row, "nope", USER, "k1")


async def test_queue_overflow_rejects_and_keeps_submission(
    make_service: ServiceFactory, engine: AsyncEngine
) -> None:
    analyzer = ControlledAnalyzer(mode="delay")
    service = await make_service(registry_with(analyzer), concurrency=1, queue=2)
    rows = await add_submissions(service, 4)
    j0 = (await service.start_analysis(rows[0], "controlled", USER, "k0")).job
    await asyncio.to_thread(analyzer.entered.acquire, True, 5)
    j1 = (await service.start_analysis(rows[1], "controlled", USER, "k1")).job
    j2 = (await service.start_analysis(rows[2], "controlled", USER, "k2")).job
    with pytest.raises(QueueFullError):
        await service.start_analysis(rows[3], "controlled", USER, "k3")
    assert await count(engine, JobRow) == 3
    assert await service.get_submission("s3") is not None
    analyzer.open_gate()
    await service.wait_finished(j0.job_id, timeout=10)
    await service.wait_finished(j1.job_id, timeout=10)
    await service.wait_finished(j2.job_id, timeout=10)
    accepted = await service.start_analysis(rows[3], "controlled", USER, "k3")
    assert accepted.created
    await service.wait_finished(accepted.job.job_id, timeout=10)


async def test_twenty_jobs_with_limit_three_and_all_results_saved(
    make_service: ServiceFactory,
) -> None:
    analyzer = ControlledAnalyzer(mode="delay")
    service = await make_service(registry_with(analyzer), concurrency=3, queue=100)
    rows = await add_submissions(service, 20)
    jobs = [
        (await service.start_analysis(r, "controlled", USER, f"k{i}")).job
        for i, r in enumerate(rows)
    ]
    for _ in range(3):
        await asyncio.to_thread(analyzer.entered.acquire, True, 5)
    assert analyzer.current_concurrency == 3
    assert (service.executor.running_count, service.executor.pending_count) == (3, 17)
    analyzer.open_gate()
    done = [await service.wait_finished(j.job_id, timeout=20) for j in jobs]
    assert analyzer.peak_concurrency == 3 and controlled_started(analyzer) == 20
    assert {j.status for j in done} == {JobStatus.SUCCEEDED}
    assert len(await service.reports("s0")) == 1


async def test_cancel_pending_and_running(make_service: ServiceFactory) -> None:
    analyzer = ControlledAnalyzer(mode="hang")
    service = await make_service(registry_with(analyzer), concurrency=1, queue=5)
    first, second = await add_submissions(service, 2)
    running = (await service.start_analysis(first, "controlled", USER, "k0")).job
    await asyncio.to_thread(analyzer.entered.acquire, True, 5)
    waiting = (await service.start_analysis(second, "controlled", USER, "k1")).job

    cancelled_waiting = await service.cancel(waiting.job_id)
    assert cancelled_waiting is not None and cancelled_waiting.status is JobStatus.CANCELLED
    assert service.executor.pending_count == 0 and controlled_started(analyzer) == 1

    cancelled_running = await service.cancel(running.job_id)
    assert cancelled_running is not None and cancelled_running.status is JobStatus.CANCELLED
    assert cancelled_running.finished_at is not None
    assert await service.reports("s0") == []
    analyzer.release_hung()


async def test_cancel_of_finished_job_changes_nothing(make_service: ServiceFactory) -> None:
    service = await make_service()
    (row,) = await add_submissions(service)
    job = (await service.start_analysis(row, "length", USER, "k")).job
    await service.wait_finished(job.job_id, timeout=10)
    after = await service.cancel(job.job_id)
    assert after is not None and after.status is JobStatus.SUCCEEDED
    assert len(await service.reports("s0")) == 1


async def test_timeout_sets_timed_out(make_service: ServiceFactory) -> None:
    analyzer = ControlledAnalyzer(mode="hang")
    service = await make_service(registry_with(analyzer), timeout=0.2)
    (row,) = await add_submissions(service)
    job = (await service.start_analysis(row, "controlled", USER, "k")).job
    done = await service.wait_finished(job.job_id, timeout=10)
    assert done.status is JobStatus.TIMED_OUT and done.error_code == "timeout"
    assert await service.reports("s0") == []
    analyzer.release_hung()


async def test_adapter_error_isolated_and_retry_creates_new_attempt(
    make_service: ServiceFactory,
) -> None:
    service = await make_service(extended_registry(), concurrency=3)
    rows = await add_submissions(service, 3)
    jobs = [
        (await service.start_analysis(rows[0], "boom", USER, "a")).job,
        (await service.start_analysis(rows[1], "length", USER, "b")).job,
        (await service.start_analysis(rows[2], "length", USER, "c")).job,
    ]
    done = [await service.wait_finished(j.job_id, timeout=10) for j in jobs]
    assert [j.status for j in done] == [JobStatus.FAILED, JobStatus.SUCCEEDED, JobStatus.SUCCEEDED]
    assert done[0].error_code == "analysis_failed"

    same = await service.start_analysis(rows[0], "boom", USER, "a")
    assert same.job.job_id == done[0].job_id and not same.created
    retry = await service.start_analysis(rows[0], "boom", USER, "a-retry")
    assert retry.created and retry.job.attempt_no == 2
    await service.wait_finished(retry.job.job_id, timeout=10)
    first = await service.get_job(done[0].job_id)
    assert first is not None and first.status is JobStatus.FAILED


async def test_second_key_while_active_is_rejected(make_service: ServiceFactory) -> None:
    analyzer = ControlledAnalyzer(mode="delay")
    service = await make_service(registry_with(analyzer))
    (row,) = await add_submissions(service)
    first = (await service.start_analysis(row, "controlled", USER, "k1")).job
    with pytest.raises(JobInProgressError):
        await service.start_analysis(row, "controlled", USER, "k2")
    analyzer.open_gate()
    await service.wait_finished(first.job_id, timeout=10)
    rerun = await service.start_analysis(row, "controlled", USER, "k2")
    assert rerun.job.attempt_no == 2
    await service.wait_finished(rerun.job.job_id, timeout=10)


async def test_parallel_requests_with_one_key_create_one_job(
    make_service: ServiceFactory, engine: AsyncEngine
) -> None:
    analyzer = ControlledAnalyzer()
    service = await make_service(registry_with(analyzer))
    (row,) = await add_submissions(service)
    results = await asyncio.gather(
        *(service.start_analysis(row, "controlled", USER, "race") for _ in range(20))
    )
    assert len({r.job.job_id for r in results}) == 1
    assert sum(r.created for r in results) == 1
    await service.wait_finished(results[0].job.job_id, timeout=10)
    assert await count(engine, JobRow) == 1 and controlled_started(analyzer) == 1


async def test_parallel_requests_with_different_keys_allow_one_active(
    make_service: ServiceFactory, engine: AsyncEngine
) -> None:
    analyzer = ControlledAnalyzer(mode="delay")
    service = await make_service(registry_with(analyzer))
    (row,) = await add_submissions(service)
    outcomes = await asyncio.gather(
        *(service.start_analysis(row, "controlled", USER, f"k{i}") for i in range(10)),
        return_exceptions=True,
    )
    created = [o for o in outcomes if not isinstance(o, BaseException)]
    errors = [o for o in outcomes if isinstance(o, BaseException)]
    assert len(created) == 1 and len(errors) == 9
    assert all(isinstance(e, JobInProgressError) for e in errors)
    assert await count(engine, JobRow) == 1
    analyzer.open_gate()
    await service.wait_finished(created[0].job.job_id, timeout=10)


async def test_rollback_leaves_no_succeeded_status_without_report(
    make_service: ServiceFactory, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken_add(self: ReportStore, session: Any, **kwargs: Any) -> None:
        raise RuntimeError("сбой записи отчёта")

    monkeypatch.setattr(ReportStore, "add", broken_add)
    service = await make_service()
    (row,) = await add_submissions(service)
    job = (await service.start_analysis(row, "length", USER, "k")).job
    done = await service.wait_finished(job.job_id, timeout=10)
    assert done.status is JobStatus.FAILED and done.error_code == "internal_error"
    assert await count(engine, ReportRow) == 0


async def test_history_is_readable_after_restart_and_unfinished_are_resolved(
    make_service: ServiceFactory, engine: AsyncEngine
) -> None:
    first = await make_service()
    (row,) = await add_submissions(first)
    finished = (await first.start_analysis(row, "length", USER, "done")).job
    await first.wait_finished(finished.job_id, timeout=10)
    await first.stop()

    store = JobStore()
    stale = AnalysisJob(
        "job-running",
        "s0",
        row.content_hash,
        "template",
        "cfg",
        JobStatus.RUNNING,
        1,
        now(),
        USER,
        "k-run",
    )
    waiting = AnalysisJob(
        "job-pending",
        "s0",
        row.content_hash,
        "declaration",
        "cfg",
        JobStatus.PENDING,
        1,
        now(),
        USER,
        "k-wait",
    )
    async with make_sessions(engine)() as session, session.begin():
        await store.insert(session, stale)
        await store.insert(session, waiting)

    second = await make_service()
    history = await second.get_job(finished.job_id)
    assert history is not None and history.status is JobStatus.SUCCEEDED
    assert len(await second.reports("s0")) == 1
    interrupted = await second.get_job("job-running")
    assert interrupted is not None and interrupted.status is JobStatus.FAILED
    assert interrupted.error_code == ERROR_INTERRUPTED
    resumed = await second.wait_finished("job-pending", timeout=10)
    assert resumed.status in (JobStatus.SUCCEEDED, JobStatus.FAILED)
    assert resumed.started_at is not None


async def test_pending_jobs_beyond_queue_limit_are_fed_from_database(
    make_service: ServiceFactory, engine: AsyncEngine
) -> None:
    service = await make_service(start=False)
    (row,) = await add_submissions(service, 1)
    store = JobStore()
    async with make_sessions(engine)() as session, session.begin():
        for i, name in enumerate(["length", "template", "declaration", "missing-explanation"]):
            await store.insert(
                session,
                AnalysisJob(
                    f"p{i}",
                    "s0",
                    row.content_hash,
                    name,
                    "cfg",
                    JobStatus.PENDING,
                    1,
                    now(),
                    USER,
                    f"k{i}",
                ),
            )
    small = await make_service(concurrency=1, queue=1)
    done = [await small.wait_finished(f"p{i}", timeout=10) for i in range(4)]
    assert all(j.started_at is not None for j in done)


async def test_stop_marks_running_as_interrupted_and_pending_stay_pending(
    make_service: ServiceFactory,
) -> None:
    analyzer = ControlledAnalyzer(mode="hang")
    service = await make_service(registry_with(analyzer), concurrency=1, grace=0.2)
    first, second = await add_submissions(service, 2)
    running = (await service.start_analysis(first, "controlled", USER, "a")).job
    await asyncio.to_thread(analyzer.entered.acquire, True, 5)
    waiting = (await service.start_analysis(second, "controlled", USER, "b")).job
    await service.stop()
    analyzer.release_hung()
    after_running = await service.get_job(running.job_id)
    after_waiting = await service.get_job(waiting.job_id)
    assert after_running is not None and after_running.error_code == ERROR_INTERRUPTED
    assert after_waiting is not None and after_waiting.status is JobStatus.PENDING
    assert [t for t in asyncio.all_tasks() if t.get_name().startswith("job")] == []


async def test_config_change_changes_config_hash(make_service: ServiceFactory) -> None:
    old, new = ControlledAnalyzer("c-old"), ControlledAnalyzer("c-new")
    new.analyzer_version = "2.0"
    service = await make_service(registry_with(old, new))
    assert service.config_hash("c-old") != service.config_hash("c-new")
    assert service.config_hash("c-old") == service.config_hash("c-old")
    with pytest.raises(UnknownAnalyzerError):
        service.config_hash("missing")