"""Схема БД. Ограничения описаны здесь и повторены миграцией Alembic"""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

STATUSES = ("pending", "running", "succeeded", "failed", "timed_out", "cancelled")
Json = JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    pass


class SubmissionRow(Base):
    """Неизменяемая версия сдачи: строка только добавляется"""

    __tablename__ = "submissions"

    submission_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    student_id: Mapped[str] = mapped_column(String(128), index=True)
    assignment_id: Mapped[str] = mapped_column(String(128), index=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    schema_version: Mapped[int] = mapped_column(Integer)
    submitted_at: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    code: Mapped[str] = mapped_column(Text)
    template_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    ai_declaration: Mapped[dict[str, Any]] = mapped_column(Json)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class JobRow(Base):
    __tablename__ = "analysis_jobs"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    submission_id: Mapped[str] = mapped_column(ForeignKey("submissions.submission_id"))
    submission_hash: Mapped[str] = mapped_column(String(64))
    analyzer_id: Mapped[str] = mapped_column(String(128))
    config_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    attempt_no: Mapped[int] = mapped_column(Integer)
    requested_by: Mapped[str] = mapped_column(String(128))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in STATUSES) + ")", name="ck_job_status"
        ),
        UniqueConstraint("requested_by", "idempotency_key", name="uq_job_idempotency"),
        UniqueConstraint(
            "submission_id", "analyzer_id", "config_hash", "attempt_no", name="uq_job_attempt"
        ),
        Index(
            "uq_job_active",
            "submission_id",
            "analyzer_id",
            "config_hash",
            unique=True,
            postgresql_where=text("status IN ('pending', 'running')"),
            sqlite_where=text("status IN ('pending', 'running')"),
        ),
        Index("ix_job_status_created", "status", "created_at"),
    )


class ReportRow(Base):
    __tablename__ = "analysis_reports"

    report_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("analysis_jobs.job_id"), unique=True)
    submission_id: Mapped[str] = mapped_column(
        ForeignKey("submissions.submission_id"), index=True
    )
    analyzer_id: Mapped[str] = mapped_column(String(128))
    payload: Mapped[dict[str, Any]] = mapped_column(Json)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))