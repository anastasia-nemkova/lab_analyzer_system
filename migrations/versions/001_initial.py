"""Сдачи, задания, отчёты

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "001"
down_revision = None
branch_labels = None
depends_on = None

STATUSES = ("pending", "running", "succeeded", "failed", "timed_out", "cancelled")
ACTIVE = sa.text("status IN ('pending', 'running')")


def _json() -> sa.types.TypeEngine:  # type: ignore[type-arg]
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "submissions",
        sa.Column("submission_id", sa.String(128), primary_key=True),
        sa.Column("student_id", sa.String(128), nullable=False),
        sa.Column("assignment_id", sa.String(128), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("schema_version", sa.Integer, nullable=False),
        sa.Column("submitted_at", sa.String(64), nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("code", sa.Text, nullable=False),
        sa.Column("template_id", sa.String(128), nullable=True),
        sa.Column("ai_declaration", _json(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_submissions_student_id", "submissions", ["student_id"])
    op.create_index("ix_submissions_assignment_id", "submissions", ["assignment_id"])

    op.create_table(
        "analysis_jobs",
        sa.Column("job_id", sa.String(64), primary_key=True),
        sa.Column(
            "submission_id",
            sa.String(128),
            sa.ForeignKey("submissions.submission_id"),
            nullable=False,
        ),
        sa.Column("submission_hash", sa.String(64), nullable=False),
        sa.Column("analyzer_id", sa.String(128), nullable=False),
        sa.Column("config_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempt_no", sa.Integer, nullable=False),
        sa.Column("requested_by", sa.String(128), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.Text, nullable=True),
        sa.CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in STATUSES) + ")", name="ck_job_status"
        ),
        sa.UniqueConstraint("requested_by", "idempotency_key", name="uq_job_idempotency"),
        sa.UniqueConstraint(
            "submission_id", "analyzer_id", "config_hash", "attempt_no", name="uq_job_attempt"
        ),
    )
    op.create_index(
        "uq_job_active",
        "analysis_jobs",
        ["submission_id", "analyzer_id", "config_hash"],
        unique=True,
        postgresql_where=ACTIVE,
        sqlite_where=ACTIVE,
    )
    op.create_index("ix_job_status_created", "analysis_jobs", ["status", "created_at"])

    op.create_table(
        "analysis_reports",
        sa.Column("report_id", sa.String(64), primary_key=True),
        sa.Column(
            "job_id",
            sa.String(64),
            sa.ForeignKey("analysis_jobs.job_id"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "submission_id",
            sa.String(128),
            sa.ForeignKey("submissions.submission_id"),
            nullable=False,
        ),
        sa.Column("analyzer_id", sa.String(128), nullable=False),
        sa.Column("payload", _json(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_analysis_reports_submission_id", "analysis_reports", ["submission_id"])

    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            """
            CREATE OR REPLACE FUNCTION forbid_submission_update() RETURNS trigger AS $$
            BEGIN
                RAISE EXCEPTION 'submissions are immutable';
            END;
            $$ LANGUAGE plpgsql
            """
        )
        op.execute("DROP TRIGGER IF EXISTS submissions_immutable ON submissions")
        op.execute(
            "CREATE TRIGGER submissions_immutable BEFORE UPDATE ON submissions "
            "FOR EACH ROW EXECUTE FUNCTION forbid_submission_update()"
        )


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS submissions_immutable ON submissions")
        op.execute("DROP FUNCTION IF EXISTS forbid_submission_update()")
    op.drop_table("analysis_reports")
    op.drop_table("analysis_jobs")
    op.drop_table("submissions")