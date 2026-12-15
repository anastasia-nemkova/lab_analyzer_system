"""
FastAPI-приложение. 
Коды ответов:
    202 задание принято; 
    200/201 чтение и создание сдач; 
    400 ошибка данных; 
    401 нет токена;
    403 чужой student_id при создании; 
    404 объект недоступен или не существует;
    409 конфликт; 
    422 неверный запрос; 
    429 очередь заполнена
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from lab_analyzer.adapters import STATUS_BY_ERROR_CODE
from lab_analyzer.api.auth import Principal, TokenAuth, load_auth
from lab_analyzer.api.settings import Settings
from lab_analyzer.config import DEFAULT_CONFIG, AppConfig, load_config
from lab_analyzer.errors import SubmissionError
from lab_analyzer.jobs.backends import AnalysisBackend, SubprocessBackend, ThreadBackend
from lab_analyzer.jobs.models import (
    AnalysisJob,
    ExecutorClosedError,
    IdempotencyConflictError,
    JobInProgressError,
    JobStatus,
    QueueFullError,
    UnknownAnalyzerError,
)
from lab_analyzer.jobs.registries import builtin_registry
from lab_analyzer.jobs.service import JobService
from lab_analyzer.parsing import parse_submission
from lab_analyzer.registry import AnalyzerRegistry
from lab_analyzer.storage.database import make_engine, make_sessions
from lab_analyzer.storage.tables import SubmissionRow

logger = logging.getLogger(__name__)


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    analyzer_id: str = Field(min_length=1, max_length=128)


def _error(status: int, code: str, message: str, **headers: str) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status_code=status, headers=headers
    )


def job_json(job: AnalysisJob) -> dict[str, Any]:
    return {
        "job_id": job.job_id,
        "submission_id": job.submission_id,
        "submission_hash": job.submission_hash,
        "analyzer_id": job.analyzer_id,
        "config_hash": job.config_hash,
        "status": job.status.value,
        "attempt_no": job.attempt_no,
        "created_at": job.created_at.isoformat(),
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "error": (
            {"code": job.error_code, "message": job.error_message} if job.error_code else None
        ),
    }


def create_app(
    settings: Settings,
    *,
    registry: AnalyzerRegistry | None = None,
    backend: AnalysisBackend | None = None,
    auth: TokenAuth | None = None,
    engine: AsyncEngine | None = None,
) -> FastAPI:
    lab: AppConfig = DEFAULT_CONFIG if settings.lab_config is None else load_config(
        settings.lab_config
    )
    reg = registry if registry is not None else builtin_registry()
    token_auth = auth if auth is not None else load_auth(settings.auth_config)
    db = engine if engine is not None else make_engine(settings.database_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        chosen = backend
        if chosen is None:
            chosen = (
                ThreadBackend(reg, settings.concurrency_limit)
                if settings.backend == "thread"
                else SubprocessBackend()
            )
        service = JobService(
            make_sessions(db), reg, lab.context(), chosen,
            concurrency_limit=settings.concurrency_limit,
            queue_limit=settings.queue_limit,
            job_timeout=settings.job_timeout,
        )
        await service.start()
        app.state.service = service
        try:
            yield
        finally:
            await service.stop()
            await db.dispose()

    app = FastAPI(title="Lab Analyzer", lifespan=lifespan)

    def principal(
        authorization: Annotated[str | None, Header()] = None,
    ) -> Principal:
        token = None
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        found = token_auth.authenticate(token)
        if found is None:
            raise HTTPException(401, "Требуется действительный токен",
                                headers={"WWW-Authenticate": "Bearer"})
        return found

    def service_of(request: Request) -> JobService:
        service: JobService = request.app.state.service
        return service

    async def visible_submission(
        service: JobService, who: Principal, submission_id: str
    ) -> SubmissionRow:
        """Недоступная сдача неотличима от несуществующей"""
        row = await service.get_submission(submission_id)
        if row is None or not who.can_view(row.student_id, row.assignment_id):
            raise HTTPException(404, "Сдача не найдена")
        return row

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
        codes = {401: "unauthorized", 403: "forbidden", 404: "not_found"}
        return _error(exc.status_code, codes.get(exc.status_code, "error"), str(exc.detail),
                      **{k: v for k, v in (exc.headers or {}).items()})

    @app.post("/submissions")
    async def create_submission(
        who: Annotated[Principal, Depends(principal)],
        service: Annotated[JobService, Depends(service_of)], 
        payload: Annotated[dict[str, Any], Body()]
    ) -> JSONResponse:
        try:
            submission = parse_submission(payload)
            if who.role != "student" or submission.student_id != who.subject:
                raise HTTPException(403, "Сдачу можно создать только от своего имени")
            result = await service.accept_submission(submission)
        except SubmissionError as exc:
            status = STATUS_BY_ERROR_CODE.get(exc.code, 400)
            return JSONResponse({"error": exc.to_dict()}, status_code=status)
        return JSONResponse(
            {"status": result.status, "submission_id": result.submission_id,
             "content_hash": result.content_hash},
            status_code=201 if result.status == "accepted" else 200,
        )

    @app.post("/submissions/{submission_id}/analysis", status_code=202)
    async def start_analysis(
        submission_id: str,
        body: AnalysisRequest,
        who: Annotated[Principal, Depends(principal)],
        service: Annotated[JobService, Depends(service_of)],
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ) -> JSONResponse:
        row = await visible_submission(service, who, submission_id)
        try:
            started = await service.start_analysis(
                row, body.analyzer_id, who.subject, idempotency_key
            )
        except UnknownAnalyzerError as exc:
            return _error(422, "unknown_analyzer", str(exc))
        except IdempotencyConflictError as exc:
            return _error(409, "idempotency_conflict", str(exc))
        except JobInProgressError as exc:
            return _error(409, "job_in_progress", str(exc))
        except QueueFullError as exc:
            return _error(429, "queue_full", str(exc), **{"Retry-After": "1"})
        except ExecutorClosedError as exc:
            return _error(503, "unavailable", str(exc))
        return JSONResponse(
            {"job": job_json(started.job), "created": started.created}, status_code=202
        )

    async def visible_job(service: JobService, who: Principal, job_id: str) -> AnalysisJob:
        job = await service.get_job(job_id)
        if job is None:
            raise HTTPException(404, "Задание не найдено")
        try:
            await visible_submission(service, who, job.submission_id)
        except HTTPException:
            raise HTTPException(404, "Задание не найдено") from None
        return job

    @app.get("/jobs/{job_id}")
    async def get_job(
        job_id: str, 
        who: Annotated[Principal, Depends(principal)], 
        service: Annotated[JobService, Depends(service_of)]
    ) -> dict[str, Any]:
        return job_json(await visible_job(service, who, job_id))

    @app.get("/submissions/{submission_id}/reports")
    async def reports(
        submission_id: str, 
        who: Annotated[Principal, Depends(principal)], 
        service: Annotated[JobService, Depends(service_of)]
    ) -> dict[str, Any]:
        await visible_submission(service, who, submission_id)
        rows = await service.reports(submission_id)
        return {
            "submission_id": submission_id,
            "reports": [
                {"job_id": r.job_id, "analyzer_id": r.analyzer_id, "report": r.payload}
                for r in rows
            ],
        }

    @app.post("/jobs/{job_id}/cancel")
    async def cancel(
        job_id: str, 
        who: Annotated[Principal, Depends(principal)], 
        service: Annotated[JobService, Depends(service_of)]
    ) -> JSONResponse:
        job = await visible_job(service, who, job_id)
        if job.status in (JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.TIMED_OUT):
            return _error(409, "job_finished", f"Задание уже завершено: {job.status.value}")
        current = await service.cancel(job_id)
        assert current is not None
        if current.status is not JobStatus.CANCELLED:
            return _error(409, "job_finished", f"Задание уже завершено: {current.status.value}")
        return JSONResponse(job_json(current))

    return app
