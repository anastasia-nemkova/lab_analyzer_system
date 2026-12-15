"""Тесты модели AnalysisJob, временных меток и допустимых переходов статусов"""

from datetime import UTC, datetime, timedelta

import pytest

from lab_analyzer.jobs.models import (
    ACTIVE_STATUSES,
    ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    AnalysisJob,
    JobStatus,
    JobTransitionError,
)


def _make_job(status: JobStatus = JobStatus.PENDING, *, attempt_no: int = 1) -> AnalysisJob:
    t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    return AnalysisJob(
        job_id="job-1",
        submission_id="sub-1",
        submission_hash="hash-1",
        analyzer_id="length",
        config_hash="cfg-1",
        status=status,
        attempt_no=attempt_no,
        created_at=t0,
    )


def test_job_fields_and_status_sets() -> None:
    job = _make_job(attempt_no=2)
    assert job.job_id == "job-1"
    assert job.submission_id == "sub-1"
    assert job.submission_hash == "hash-1"
    assert job.analyzer_id == "length"
    assert job.config_hash == "cfg-1"
    assert job.status is JobStatus.PENDING
    assert job.attempt_no == 2
    assert job.created_at is not None
    assert job.started_at is None
    assert job.finished_at is None
    assert not job.is_terminal

    assert set(ALLOWED_TRANSITIONS) == set(JobStatus)
    assert frozenset() == ACTIVE_STATUSES & TERMINAL_STATUSES
    assert set(JobStatus) == ACTIVE_STATUSES | TERMINAL_STATUSES
    for terminal_status in TERMINAL_STATUSES:
        assert ALLOWED_TRANSITIONS[terminal_status] == frozenset()


def test_valid_transitions_and_timestamps() -> None:
    t_start = datetime(2026, 12, 15, 10, 0, 1, tzinfo=UTC)
    t_end = t_start + timedelta(seconds=2)

    running = _make_job(JobStatus.PENDING).transition_to(JobStatus.RUNNING, at=t_start)
    assert running.status is JobStatus.RUNNING
    assert running.started_at == t_start
    assert running.finished_at is None
    assert not running.is_terminal

    succeeded = running.transition_to(JobStatus.SUCCEEDED, at=t_end)
    assert succeeded.status is JobStatus.SUCCEEDED
    assert succeeded.started_at == t_start
    assert succeeded.finished_at == t_end
    assert succeeded.is_terminal

    cancelled_before_start = _make_job(JobStatus.PENDING).transition_to(
        JobStatus.CANCELLED,
        at=t_end,
        error_code="cancelled",
        error_message="Отменено до старта",
    )
    assert cancelled_before_start.status is JobStatus.CANCELLED
    assert cancelled_before_start.finished_at == t_end
    assert cancelled_before_start.is_terminal


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (JobStatus.PENDING, JobStatus.SUCCEEDED),
        (JobStatus.PENDING, JobStatus.TIMED_OUT),
        (JobStatus.PENDING, JobStatus.FAILED),
        (JobStatus.RUNNING, JobStatus.PENDING),
        (JobStatus.SUCCEEDED, JobStatus.RUNNING),
        (JobStatus.FAILED, JobStatus.SUCCEEDED),
        (JobStatus.TIMED_OUT, JobStatus.RUNNING),
        (JobStatus.CANCELLED, JobStatus.RUNNING),
    ],
)
def test_forbidden_transitions_raise(source: JobStatus, target: JobStatus) -> None:
    with pytest.raises(JobTransitionError):
        _make_job(source).transition_to(target, at=datetime.now(UTC))


def test_failed_transition_records_error_metadata() -> None:
    t_start = datetime(2026, 12, 15, 10, 0, 1, tzinfo=UTC)
    t_end = t_start + timedelta(seconds=1)
    running = _make_job(JobStatus.PENDING).transition_to(JobStatus.RUNNING, at=t_start)
    failed = running.transition_to(
        JobStatus.FAILED,
        at=t_end,
        error_code="analysis_failed",
        error_message="Сбой анализатора",
    )
    assert failed.status is JobStatus.FAILED
    assert failed.error_code == "analysis_failed"
    assert failed.error_message == "Сбой анализатора"
    assert failed.finished_at == t_end
    assert failed.is_terminal


def test_job_carries_requester_and_idempotency_key() -> None:
    job = AnalysisJob(
        job_id="job-idem",
        submission_id="sub-1",
        submission_hash="hash-1",
        analyzer_id="length",
        config_hash="cfg-1",
        status=JobStatus.PENDING,
        attempt_no=1,
        created_at=datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC),
        requested_by="student-001",
        idempotency_key="idem-42",
    )
    assert job.requested_by == "student-001"
    assert job.idempotency_key == "idem-42"