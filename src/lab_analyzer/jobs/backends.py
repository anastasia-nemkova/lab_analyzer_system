"""
Исполнение синхронного analyze из ЛР 1 вне event loop сервиса.

ThreadBackend:
  - использует ThreadPoolExecutor(max_workers=concurrency_limit);
  - не блокирует event loop при вызове analyze;
  - поток в Python нельзя принудительно убить по тайм-ауту/отмене, поэтому
    при остановке ждём его не дольше shutdown_grace.

SubprocessBackend:
  - запускает дочерний процесс python -m lab_analyzer.jobs.worker;
  - при отмене или тайм-ауте принудительно завершает процесс (kill + wait),
    чтобы не оставалось бесхозных процессов.
"""

import asyncio
import importlib
import json
import logging
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol

from lab_analyzer.errors import AnalysisFailure
from lab_analyzer.jobs.serialization import (
    context_to_dict,
    report_from_dict,
    report_to_json,
    submission_to_dict,
)
from lab_analyzer.models import AnalysisContext, AnalysisReport, Submission
from lab_analyzer.registry import AnalyzerRegistry
from lab_analyzer.reporting import validate_report
from lab_analyzer.repositories import SubmissionRepository
from lab_analyzer.services import AnalysisService

logger = logging.getLogger(__name__)

class AnalysisBackend(Protocol):
    async def run(
        self,
        submission: Submission,
        analyzer_id: str,
        context: AnalysisContext,
    ) -> AnalysisReport: ...

    async def close(self) -> None: ...

class _SingleSubmissionRepository:
    """Адаптер одной сдачи под синхронный AnalysisService из ЛР 1."""

    def __init__(self, submission: Submission) -> None:
        self._submission = submission

    def get(self, submission_id: str) -> Submission | None:
        if submission_id == self._submission.submission_id:
            return self._submission
        return None

    def add(self, submission: Submission) -> None:
        raise NotImplementedError("Репозиторий одного задания доступен только для чтения")

def analyze_sync(
    registry: AnalyzerRegistry,
    submission: Submission,
    analyzer_id: str,
    context: AnalysisContext,
) -> AnalysisReport:
    repository: SubmissionRepository = _SingleSubmissionRepository(submission)
    service = AnalysisService(repository, registry)
    return service.run(submission.submission_id, analyzer_id, context)

class ThreadBackend:
    def __init__(
        self,
        registry: AnalyzerRegistry,
        max_workers: int,
        *,
        shutdown_grace: float = 5.0,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers должен быть положительным")
        self._registry = registry
        self._grace = shutdown_grace
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="job-worker")

    async def run(
        self,
        submission: Submission,
        analyzer_id: str,
        context: AnalysisContext,
    ) -> AnalysisReport:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._pool,
            analyze_sync,
            self._registry,
            submission,
            analyzer_id,
            context,
        )

    async def close(self) -> None:
        waiter = asyncio.ensure_future(asyncio.to_thread(self._pool.shutdown, True))
        done, _ = await asyncio.wait({waiter}, timeout=self._grace)
        if not done:
            logger.warning("Потоки анализа не завершились за %s с", self._grace)
            self._pool.shutdown(wait=False, cancel_futures=True)

class SubprocessBackend:
    def __init__(
        self,
        registry_path: str = "lab_analyzer.jobs.registries:builtin_registry",
        *,
        python: str | None = None,
    ) -> None:
        self._registry_path = registry_path
        self._python = python or sys.executable
        self._processes: set[asyncio.subprocess.Process] = set()

    @property
    def active_processes(self) -> int:
        return sum(1 for proc in self._processes if proc.returncode is None)

    async def run(
        self,
        submission: Submission,
        analyzer_id: str,
        context: AnalysisContext,
    ) -> AnalysisReport:
        payload = json.dumps(
            {
                "registry": self._registry_path,
                "analyzer_id": analyzer_id,
                "submission": submission_to_dict(submission),
                "context": context_to_dict(context),
            },
            ensure_ascii=False,
        ).encode("utf-8")

        process = await asyncio.create_subprocess_exec(
            self._python,
            "-m",
            "lab_analyzer.jobs.worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._processes.add(process)
        try:
            stdout, _ = await process.communicate(payload)
        except asyncio.CancelledError:
            await self._kill_process(process)
            raise
        finally:
            if process.returncode is None:
                await self._kill_process(process)
            self._processes.discard(process)

        try:
            response: dict[str, Any] = json.loads(stdout.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise AnalysisFailure(
                f"Некорректный ответ дочернего процесса (код {process.returncode})"
            ) from exc

        if not response.get("ok"):
            raise AnalysisFailure(str(response.get("message", "Ошибка процесса анализа")))

        report = report_from_dict(response["report"])
        validate_report(report, submission, context)
        return report

    @staticmethod
    async def _kill_process(process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            process.kill()
            await process.wait()

    async def close(self) -> None:
        for process in list(self._processes):
            await self._kill_process(process)
        self._processes.clear()


def load_factory(path: str) -> Callable[[], AnalyzerRegistry]:
    module_name, _, attr_name = path.partition(":")
    factory = getattr(importlib.import_module(module_name), attr_name)
    return factory  # type: ignore[no-any-return]


def encode_answer(report: AnalysisReport) -> dict[str, Any]:
    return {"ok": True, "report": report_to_json(report)}