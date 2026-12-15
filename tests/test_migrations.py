"""Alembic: миграция создаёт ту же схему, что описана моделями; ограничения БД работают."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from lab_analyzer.storage.database import drop_schema, make_engine
from lab_analyzer.storage.tables import Base

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parent.parent


async def migrate(url: str, monkeypatch: pytest.MonkeyPatch, target: str = "head") -> None:
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    await asyncio.to_thread(command.upgrade, config, target)


async def wipe(engine: AsyncEngine) -> None:
    """Миграция создаёт ещё и функцию с триггером: их create_all/drop_all не знают."""
    await drop_schema(engine)
    async with engine.begin() as connection:
        await connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
        if engine.dialect.name == "postgresql":
            await connection.execute(text("DROP FUNCTION IF EXISTS forbid_submission_update()"))


@pytest.fixture
async def migrated(
    db_url: str, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncEngine]:
    await wipe(engine)
    await migrate(db_url, monkeypatch)
    fresh = make_engine(db_url)
    yield fresh
    await fresh.dispose()
    await wipe(engine)


async def test_migration_matches_models(migrated: AsyncEngine) -> None:
    def diff(connection):  # type: ignore[no-untyped-def]
        return compare_metadata(MigrationContext.configure(connection), Base.metadata)

    async with migrated.connect() as connection:
        assert await connection.run_sync(diff) == []


async def test_constraints_exist_after_migration(migrated: AsyncEngine) -> None:
    ts = "2026-01-01T00:00:00+00:00"
    submission = (
        f"INSERT INTO submissions VALUES ('s','st','a','h',1,'t','x','y',NULL,'{{}}','{ts}')"
    )
    job = (
        "INSERT INTO analysis_jobs (job_id, submission_id, submission_hash, analyzer_id, "
        "config_hash, status, attempt_no, requested_by, idempotency_key, created_at) "
        f"VALUES ('{{id}}','s','h','an','cfg','{{status}}',{{attempt}},'u','{{key}}','{ts}')"
    )
    async with migrated.begin() as connection:
        await connection.execute(text(submission))
        await connection.execute(text(job.format(id="j1", status="pending", attempt=1, key="k1")))

    cases = [
        ("j2", "pending", 2, "k2"),
        ("j3", "succeeded", 1, "k3"),
        ("j4", "pending", 3, "k1"),
        ("j5", "paused", 3, "k5"),
    ]
    for job_id, status, attempt, key in cases:
        with pytest.raises(IntegrityError):
            async with migrated.begin() as connection:
                await connection.execute(
                    text(job.format(id=job_id, status=status, attempt=attempt, key=key))
                )

    async with migrated.begin() as connection:
        await connection.execute(text("UPDATE analysis_jobs SET status='failed'"))
        await connection.execute(text(job.format(id="j6", status="pending", attempt=2, key="k6")))


async def test_submission_update_is_forbidden_in_postgres(migrated: AsyncEngine) -> None:
    if migrated.dialect.name != "postgresql":
        pytest.skip("триггер неизменяемости создаётся только в PostgreSQL")
    async with migrated.begin() as connection:
        await connection.execute(
            text("INSERT INTO submissions VALUES ('s','st','a','h',1,'t','x','y',NULL,'{}',now())")
        )
    with pytest.raises(DBAPIError, match="immutable"):
        async with migrated.begin() as connection:
            await connection.execute(text("UPDATE submissions SET code='changed'"))