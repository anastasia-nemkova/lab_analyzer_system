"""Фикстуры pytest"""

import copy
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from lab_analyzer.app import Application, build_application, default_registry
from lab_analyzer.config import DEFAULT_CONFIG, SimilarityConfig
from lab_analyzer.importer import import_source
from lab_analyzer.jobs.adapters import ControlledAnalyzer
from lab_analyzer.jobs.backends import AnalysisBackend, ThreadBackend
from lab_analyzer.jobs.service import JobService
from lab_analyzer.models import Submission
from lab_analyzer.parsing import parse_submission
from lab_analyzer.registry import AnalyzerRegistry
from lab_analyzer.repositories import InMemorySubmissionRepository
from lab_analyzer.services import SubmissionService
from lab_analyzer.similarity_service import BaselineSimilarityService
from lab_analyzer.sources import JSONLSource
from lab_analyzer.storage.database import create_schema, drop_schema, make_engine, make_sessions
from tests.cases import RAW_EXAMPLE, changed


@pytest.fixture
def raw_submission() -> dict[str, Any]:
    return copy.deepcopy(RAW_EXAMPLE)

@pytest.fixture
def submission(raw_submission: dict[str, Any]) -> Submission:
    return parse_submission(raw_submission)

@pytest.fixture
def repository() -> InMemorySubmissionRepository:
    return InMemorySubmissionRepository()

@pytest.fixture
def service(repository: InMemorySubmissionRepository) -> SubmissionService:
    return SubmissionService(repository)

@pytest.fixture
def loaded_app() -> Application:
    corpus = Path(__file__).resolve().parent.parent / "data" / "submissions.jsonl"
    app = build_application()
    import_source(JSONLSource(corpus), app.submission_service)
    return app

def make_baseline_service(
    items: list[dict[str, Any]], **config: Any
) -> tuple[BaselineSimilarityService, SubmissionService]:
    repository = InMemorySubmissionRepository()
    intake = SubmissionService(repository)
    service = BaselineSimilarityService(repository, SimilarityConfig(**config))
    for item in items:
        accepted = intake.accept(item)
        if accepted.status == "accepted":
            service.register_submission(accepted.submission_id)
    return service, intake

@pytest.fixture
def baseline_service_factory() -> Callable[
    ..., 
    tuple[BaselineSimilarityService, SubmissionService]
    ]:
    return make_baseline_service

@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


def registry_with(*analyzers: Any) -> AnalyzerRegistry:
    registry = default_registry()
    for analyzer in analyzers:
        registry.register(analyzer.analyzer_id, lambda a=analyzer: a)  # type: ignore[misc]
    return registry


def make_submission(submission_id: str = "sub-001", **updates: Any) -> Submission:
    payload = changed(submission_id=submission_id, **updates)
    return parse_submission(payload)


@pytest.fixture(params=["sqlite", "postgres"])
def db_url(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    if request.param == "sqlite":
        return f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL не задан")
    return url


@pytest.fixture
async def engine(db_url: str) -> AsyncIterator[AsyncEngine]:
    eng = make_engine(db_url)
    await drop_schema(eng)
    await create_schema(eng)
    yield eng
    await drop_schema(eng)
    await eng.dispose()


ServiceFactory = Callable[..., Awaitable[JobService]]


@pytest.fixture
async def make_service(engine: AsyncEngine) -> AsyncIterator[ServiceFactory]:
    created: list[JobService] = []

    async def factory(
        registry: AnalyzerRegistry | None = None,
        *,
        concurrency: int = 3,
        queue: int = 100,
        timeout: float = 30.0,
        backend: AnalysisBackend | None = None,
        start: bool = True,
        grace: float = 5.0,
    ) -> JobService:
        reg = registry if registry is not None else default_registry()
        service = JobService(
            make_sessions(engine),
            reg,
            DEFAULT_CONFIG.context(),
            (
                backend
                if backend is not None
                else ThreadBackend(reg, concurrency, shutdown_grace=grace)
            ),
            concurrency_limit=concurrency,
            queue_limit=queue,
            job_timeout=timeout,
        )
        created.append(service)
        if start:
            await service.start()
        return service

    yield factory
    for service in created:
        await service.stop()

def controlled_started(analyzer: ControlledAnalyzer) -> int:
    return analyzer.started_count

def raw(submission_id: str, **updates: Any) -> dict[str, Any]:
    from tests.cases import changed

    return changed(submission_id=submission_id, **updates)