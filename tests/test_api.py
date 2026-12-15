"""HTTP API: статусы, роли, идемпотентность, отмена, права доступа и чтение после перезапуска."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from lab_analyzer.api.app import create_app
from lab_analyzer.api.auth import Principal, TokenAuth, parse_auth
from lab_analyzer.api.settings import Settings
from lab_analyzer.errors import ConfigError
from lab_analyzer.jobs.adapters import ControlledAnalyzer
from lab_analyzer.jobs.backends import ThreadBackend
from lab_analyzer.registry import AnalyzerRegistry
from lab_analyzer.storage.database import make_engine
from tests.cases import RAW_EXAMPLE, changed
from tests.conftest import registry_with

pytestmark = pytest.mark.anyio

ALICE, BOB = {"Authorization": "Bearer t-alice"}, {"Authorization": "Bearer t-bob"}
TEACHER, OTHER_TEACHER = {"Authorization": "Bearer t-teacher"}, {"Authorization": "Bearer t-other"}
AUTH = TokenAuth(
    {
        "t-alice": Principal("student", "student-001"),
        "t-bob": Principal("student", "student-002"),
        "t-teacher": Principal("teacher", "teacher-1", frozenset({"assignment-01"})),
        "t-other": Principal("teacher", "teacher-2", frozenset({"assignment-99"})),
    }
)

Run = Callable[..., AbstractAsyncContextManager[httpx.AsyncClient]]


def settings(db_url: str, **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "database_url": db_url,
        "auth_config": Path("unused"),
        "concurrency_limit": 2,
        "queue_limit": 10,
        "job_timeout": 30.0,
    }
    return Settings(**{**base, **overrides})


@pytest.fixture
def run_app(db_url: str, engine: AsyncEngine) -> Run:
    @asynccontextmanager
    async def run(
        registry: AnalyzerRegistry | None = None, **overrides: Any
    ) -> AsyncIterator[httpx.AsyncClient]:
        cfg = settings(db_url, **overrides)
        app: FastAPI = create_app(
            cfg,
            registry=registry,
            auth=AUTH,
            engine=make_engine(db_url),
            backend=(
                ThreadBackend(registry, cfg.concurrency_limit, shutdown_grace=0.2)
                if registry
                else None
            ),
        )
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                yield client

    return run


async def create(client: httpx.AsyncClient, who: dict[str, str], **updates: Any) -> httpx.Response:
    return await client.post("/submissions", json=changed(**updates), headers=who)


async def analyze(
    client: httpx.AsyncClient,
    who: dict[str, str],
    key: str,
    analyzer: str = "length",
    submission_id: str = "sub-001",
) -> httpx.Response:
    return await client.post(
        f"/submissions/{submission_id}/analysis",
        json={"analyzer_id": analyzer},
        headers={**who, "Idempotency-Key": key},
    )


async def wait_done(client: httpx.AsyncClient, who: dict[str, str], job_id: str) -> dict[str, Any]:
    service = client._transport.app.state.service  # type: ignore[attr-defined]
    await service.wait_finished(job_id, timeout=10)
    return (await client.get(f"/jobs/{job_id}", headers=who)).json()  # type: ignore[no-any-return]


async def test_authentication_required(run_app: Run) -> None:
    async with run_app() as client:
        assert (await client.post("/submissions", json=RAW_EXAMPLE)).status_code == 401
        bad = await client.get("/jobs/x", headers={"Authorization": "Bearer nope"})
        assert bad.status_code == 401 and bad.json()["error"]["code"] == "unauthorized"
        basic = await client.get("/jobs/x", headers={"Authorization": "Basic abc"})
        assert basic.status_code == 401


async def test_create_submission_statuses_and_ownership(run_app: Run) -> None:
    async with run_app() as client:
        created = await create(client, ALICE)
        assert created.status_code == 201 and created.json()["status"] == "accepted"
        again = await create(client, ALICE)
        assert again.status_code == 200 and again.json()["status"] == "duplicate"
        assert again.json()["content_hash"] == created.json()["content_hash"]
        assert (await create(client, ALICE, text="Другая версия")).status_code == 409
        assert (await create(client, ALICE, student_id="")).status_code == 400
        assert (
            await create(client, ALICE, submission_id="x", student_id="student-002")
        ).status_code == 403
        assert (await create(client, TEACHER)).status_code == 403
        invalid = await create(client, ALICE, schema_version=2, submission_id="v2")
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "unsupported_version"


async def test_analysis_is_accepted_with_202_and_idempotent(run_app: Run) -> None:
    async with run_app() as client:
        await create(client, ALICE)
        first = await analyze(client, ALICE, "k1")
        assert first.status_code == 202 and first.json()["created"] is True
        job_id = first.json()["job"]["job_id"]
        replay = await analyze(client, ALICE, "k1")
        assert replay.status_code == 202 and replay.json()["created"] is False
        assert replay.json()["job"]["job_id"] == job_id
        conflict = await analyze(client, ALICE, "k1", analyzer="template")
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "idempotency_conflict"
        done = await wait_done(client, ALICE, job_id)
        assert done["status"] == "succeeded" and done["attempt_no"] == 1
        assert done["error"] is None and done["submission_hash"]


async def test_request_validation(run_app: Run) -> None:
    async with run_app() as client:
        await create(client, ALICE)
        missing_key = await client.post(
            "/submissions/sub-001/analysis", json={"analyzer_id": "length"}, headers=ALICE
        )
        assert missing_key.status_code == 422
        assert (await analyze(client, ALICE, "k", analyzer="nope")).json()["error"]["code"] == (
            "unknown_analyzer"
        )
        extra = await client.post(
            "/submissions/sub-001/analysis",
            headers={**ALICE, "Idempotency-Key": "k"},
            json={"analyzer_id": "length", "x": 1},
        )
        assert extra.status_code == 422


async def test_queue_full_returns_429(run_app: Run) -> None:
    analyzer = ControlledAnalyzer(mode="delay")
    async with run_app(registry_with(analyzer), concurrency_limit=1, queue_limit=1) as client:
        for i in range(3):
            await create(client, ALICE, submission_id=f"s{i}")
        assert (await analyze(client, ALICE, "k0", "controlled", "s0")).status_code == 202
        await asyncio.to_thread(analyzer.entered.acquire, True, 5)
        assert (await analyze(client, ALICE, "k1", "controlled", "s1")).status_code == 202
        full = await analyze(client, ALICE, "k2", "controlled", "s2")
        assert full.status_code == 429 and full.headers["retry-after"] == "1"
        assert full.json()["error"]["code"] == "queue_full"
        assert (await client.get("/submissions/s2/reports", headers=ALICE)).status_code == 200
        analyzer.open_gate()


async def test_job_and_report_access_rules(run_app: Run) -> None:
    async with run_app() as client:
        await create(client, ALICE)
        job_id = (await analyze(client, ALICE, "k")).json()["job"]["job_id"]
        await wait_done(client, ALICE, job_id)

        assert (await client.get(f"/jobs/{job_id}", headers=ALICE)).status_code == 200
        assert (await client.get(f"/jobs/{job_id}", headers=TEACHER)).status_code == 200
        own = await client.get("/submissions/sub-001/reports", headers=ALICE)
        assert own.status_code == 200 and len(own.json()["reports"]) == 1
        teacher_reports = await client.get("/submissions/sub-001/reports", headers=TEACHER)
        assert teacher_reports.status_code == 200

        missing = await client.get("/jobs/does-not-exist", headers=BOB)
        for who in (BOB, OTHER_TEACHER):
            foreign_job = await client.get(f"/jobs/{job_id}", headers=who)
            assert foreign_job.status_code == 404
            assert foreign_job.json() == missing.json()
            who_reports = await client.get("/submissions/sub-001/reports", headers=who)
            assert who_reports.status_code == 404
            assert (await analyze(client, who, "x")).status_code == 404
            assert (await client.post(f"/jobs/{job_id}/cancel", headers=who)).status_code == 404
        assert (await client.get("/submissions/nope/reports", headers=ALICE)).status_code == 404


async def test_cancel_running_job_over_http(run_app: Run) -> None:
    analyzer = ControlledAnalyzer(mode="hang")
    async with run_app(registry_with(analyzer)) as client:
        await create(client, ALICE)
        job_id = (await analyze(client, ALICE, "k", "controlled")).json()["job"]["job_id"]
        await asyncio.to_thread(analyzer.entered.acquire, True, 5)
        cancelled = await client.post(f"/jobs/{job_id}/cancel", headers=ALICE)
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
        alice_reports = await client.get("/submissions/sub-001/reports", headers=ALICE)
        assert alice_reports.json()["reports"] == []
        again = await client.post(f"/jobs/{job_id}/cancel", headers=ALICE)
        assert again.status_code == 200 and again.json()["status"] == "cancelled"
        analyzer.release_hung()


async def test_cancel_finished_job_conflicts(run_app: Run) -> None:
    async with run_app() as client:
        await create(client, ALICE)
        job_id = (await analyze(client, ALICE, "k")).json()["job"]["job_id"]
        await wait_done(client, ALICE, job_id)
        late = await client.post(f"/jobs/{job_id}/cancel", headers=ALICE)
        assert late.status_code == 409 and late.json()["error"]["code"] == "job_finished"


async def test_failed_job_reports_error_and_second_active_job_conflicts(run_app: Run) -> None:
    broken, slow = ControlledAnalyzer("broken", "error"), ControlledAnalyzer("slow", "delay")
    async with run_app(registry_with(broken, slow)) as client:
        await create(client, ALICE)
        failed_id = (await analyze(client, ALICE, "a", "broken")).json()["job"]["job_id"]
        failed = await wait_done(client, ALICE, failed_id)
        assert failed["status"] == "failed" and failed["error"]["code"] == "analysis_failed"
        await analyze(client, ALICE, "b", "slow")
        await asyncio.to_thread(slow.entered.acquire, True, 5)
        duplicate = await analyze(client, ALICE, "c", "slow")
        assert duplicate.status_code == 409
        assert duplicate.json()["error"]["code"] == "job_in_progress"
        slow.open_gate()


async def test_state_is_readable_after_restart(run_app: Run) -> None:
    async with run_app() as client:
        await create(client, ALICE)
        job_id = (await analyze(client, ALICE, "k")).json()["job"]["job_id"]
        await wait_done(client, ALICE, job_id)
        report_before = (await client.get("/submissions/sub-001/reports", headers=ALICE)).json()
    async with run_app() as client:
        job = await client.get(f"/jobs/{job_id}", headers=ALICE)
        assert job.status_code == 200 and job.json()["status"] == "succeeded"
        after = (await client.get("/submissions/sub-001/reports", headers=ALICE)).json()
        assert after == report_before
        replay = await analyze(client, ALICE, "k")
        assert replay.json()["job"]["job_id"] == job_id and replay.json()["created"] is False


def test_token_config_validation() -> None:
    auth = parse_auth(
        {"tokens": {"abc": {"role": "teacher", "subject": "t", "assignments": ["a1"]}}}
    )
    principal = auth.authenticate("abc")
    assert principal is not None and principal.can_view("anyone", "a1")
    assert not principal.can_view("anyone", "a2")
    assert auth.authenticate("") is None and auth.authenticate(None) is None
    for bad in (
        {},
        {"tokens": {"t": {"role": "admin", "subject": "x"}}},
        {"tokens": {"t": {"role": "student"}}},
        {"tokens": {" ": {"role": "student", "subject": "x"}}},
    ):
        with pytest.raises(ConfigError):
            parse_auth(bad)


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///x.db")
    monkeypatch.setenv("LAB_AUTH_CONFIG", str(tmp_path / "a.json"))
    monkeypatch.setenv("LAB_CONCURRENCY", "5")
    loaded = Settings.from_env()
    assert loaded.concurrency_limit == 5 and loaded.backend == "thread"
    monkeypatch.setenv("LAB_BACKEND", "fork")
    with pytest.raises(ValueError):
        Settings.from_env()