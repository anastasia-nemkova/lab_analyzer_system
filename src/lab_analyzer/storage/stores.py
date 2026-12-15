"""
Операции над таблицами
"""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from lab_analyzer.jobs.models import (
    ERROR_INTERRUPTED,
    AnalysisJob,
    JobStatus,
)
from lab_analyzer.models import AIDeclaration, Submission
from lab_analyzer.storage.tables import JobRow, ReportRow, SubmissionRow


def aware(value: datetime | None) -> datetime | None:
    """SQLite возвращает время без пояса; в БД всегда хранится UTC"""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def now() -> datetime:
    return datetime.now(UTC)


def submission_row(
    submission: Submission, content_hash: str, created_at: datetime
) -> SubmissionRow:
    return SubmissionRow(
        submission_id=submission.submission_id,
        student_id=submission.student_id,
        assignment_id=submission.assignment_id,
        content_hash=content_hash,
        schema_version=submission.schema_version,
        submitted_at=submission.submitted_at,
        text=submission.text,
        code=submission.code,
        template_id=submission.template_id,
        ai_declaration={
            "used": submission.ai_declaration.used,
            "tool": submission.ai_declaration.tool,
            "purpose": submission.ai_declaration.purpose,
            "verified_by_student": submission.ai_declaration.verified_by_student,
        },
        created_at=created_at,
    )


def to_submission(row: SubmissionRow) -> Submission:
    return Submission(
        schema_version=row.schema_version,
        submission_id=row.submission_id,
        student_id=row.student_id,
        assignment_id=row.assignment_id,
        submitted_at=row.submitted_at,
        text=row.text,
        code=row.code,
        template_id=row.template_id,
        ai_declaration=AIDeclaration(**row.ai_declaration),
    )


class SubmissionStore:
    async def get(self, session: AsyncSession, submission_id: str) -> SubmissionRow | None:
        return await session.get(SubmissionRow, submission_id)

    async def add(self, session: AsyncSession, row: SubmissionRow) -> None:
        session.add(row)
        await session.flush()

    async def all(self, session: AsyncSession) -> list[SubmissionRow]:
        result = await session.execute(select(SubmissionRow).order_by(SubmissionRow.created_at))
        return list(result.scalars())

def to_job(row: JobRow) -> AnalysisJob:
    created = aware(row.created_at)
    if created is None:
        raise ValueError(f"У задания {row.job_id} отсутствует created_at")
    return AnalysisJob(
        job_id=row.job_id,
        submission_id=row.submission_id,
        submission_hash=row.submission_hash,
        analyzer_id=row.analyzer_id,
        config_hash=row.config_hash,
        status=JobStatus(row.status),
        attempt_no=row.attempt_no,
        created_at=created,
        requested_by=row.requested_by,
        idempotency_key=row.idempotency_key,
        started_at=aware(row.started_at),
        finished_at=aware(row.finished_at),
        error_code=row.error_code,
        error_message=row.error_message,
    )

class JobStore:
    async def insert(self, session: AsyncSession, job: AnalysisJob) -> None:
        session.add(
            JobRow(
                job_id=job.job_id,
                submission_id=job.submission_id,
                submission_hash=job.submission_hash,
                analyzer_id=job.analyzer_id,
                config_hash=job.config_hash,
                status=job.status.value,
                attempt_no=job.attempt_no,
                requested_by=job.requested_by,
                idempotency_key=job.idempotency_key,
                created_at=job.created_at,
                started_at=job.started_at,
                finished_at=job.finished_at,
                error_code=job.error_code,
                error_message=job.error_message,
            )
        )
        await session.flush()

    async def get(self, session: AsyncSession, job_id: str) -> AnalysisJob | None:
        row = await session.get(JobRow, job_id)
        return to_job(row) if row else None

    async def find_by_key(
        self, session: AsyncSession, requested_by: str, key: str
    ) -> AnalysisJob | None:
        result = await session.execute(
            select(JobRow).where(JobRow.requested_by == requested_by, JobRow.idempotency_key == key)
        )
        row = result.scalar_one_or_none()
        return to_job(row) if row else None

    async def next_attempt(
        self, session: AsyncSession, submission_id: str, analyzer_id: str, config_hash: str
    ) -> int:
        result = await session.execute(
            select(func.max(JobRow.attempt_no)).where(
                JobRow.submission_id == submission_id,
                JobRow.analyzer_id == analyzer_id,
                JobRow.config_hash == config_hash,
            )
        )
        return (result.scalar() or 0) + 1

    async def transition(
        self,
        session: AsyncSession,
        job_id: str,
        target: JobStatus,
        expected: frozenset[JobStatus],
        **fields: Any,
    ) -> bool:
        """
        Условное обновление: выигрывает тот, кто первым зафиксировал переход.
        False — задание уже в другом статусе, ничего не изменено.
        """
        result = await session.execute(
            update(JobRow)
            .where(JobRow.job_id == job_id, JobRow.status.in_([s.value for s in expected]))
            .values(status=target.value, **fields)
        )
        return result.rowcount == 1  # type: ignore[attr-defined, no-any-return]

    async def pending(self, session: AsyncSession, limit: int) -> list[AnalysisJob]:
        result = await session.execute(
            select(JobRow)
            .where(JobRow.status == JobStatus.PENDING.value)
            .order_by(JobRow.created_at, JobRow.job_id)
            .limit(limit)
        )
        return [to_job(row) for row in result.scalars()]

    async def interrupt_running(self, session: AsyncSession, finished_at: datetime) -> list[str]:
        """После рестарта выполнявшиеся попытки считаются прерванными"""
        result = await session.execute(
            select(JobRow.job_id).where(JobRow.status == JobStatus.RUNNING.value)
        )
        ids = list(result.scalars())
        if ids:
            await session.execute(
                update(JobRow)
                .where(JobRow.job_id.in_(ids), JobRow.status == JobStatus.RUNNING.value)
                .values(
                    status=JobStatus.FAILED.value,
                    error_code=ERROR_INTERRUPTED,
                    error_message="Выполнение прервано перезапуском сервиса",
                    finished_at=finished_at,
                )
            )
        return ids

class ReportStore:
    async def add(
        self,
        session: AsyncSession,
        *,
        report_id: str,
        job_id: str,
        submission_id: str,
        analyzer_id: str,
        payload: dict[str, Any],
        created_at: datetime,
    ) -> None:
        session.add(
            ReportRow(
                report_id=report_id,
                job_id=job_id,
                submission_id=submission_id,
                analyzer_id=analyzer_id,
                payload=payload,
                created_at=created_at,
            )
        )
        await session.flush()

    async def for_submission(
        self, session: AsyncSession, submission_id: str
    ) -> Sequence[ReportRow]:
        result = await session.execute(
            select(ReportRow)
            .where(ReportRow.submission_id == submission_id)
            .order_by(ReportRow.created_at, ReportRow.report_id)
        )
        return list(result.scalars())

    async def for_job(self, session: AsyncSession, job_id: str) -> ReportRow | None:
        result = await session.execute(select(ReportRow).where(ReportRow.job_id == job_id))
        return result.scalar_one_or_none()