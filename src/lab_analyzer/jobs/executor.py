"""
Ограниченный исполнитель заданий на asyncio
"""

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from lab_analyzer.errors import AnalysisFailure
from lab_analyzer.jobs.models import (
    ERROR_ANALYSIS,
    ERROR_CANCELLED,
    ERROR_INTERNAL,
    ERROR_INTERRUPTED,
    ERROR_TIMEOUT,
    AnalysisJob,
    ExecutorClosedError,
    QueueFullError,
)

logger = logging.getLogger(__name__)

JobHandler = Callable[[AnalysisJob], Awaitable[Any]]

class JobLifecycle(Protocol):
    """Обработчик переходов состояния задания при выполнении"""

    async def on_started(self, job: AnalysisJob) -> bool: ...
    async def on_succeeded(self, job: AnalysisJob, result: Any) -> None: ...
    async def on_failed(self, job: AnalysisJob, code: str, message: str) -> None: ...
    async def on_timed_out(self, job: AnalysisJob, code: str, message: str) -> None: ...
    async def on_cancelled(self, job: AnalysisJob, code: str, message: str) -> None: ...
    async def on_interrupted(self, job: AnalysisJob, code: str, message: str) -> None: ...
    async def on_idle(self) -> None: ...

class Reservation:
    """Зарезервированный слот в очереди; должен быть подтверждён (commit) или снят (release)"""

    def __init__(self, executor: "JobExecutor") -> None:
        self._executor: JobExecutor | None = executor

    def commit(self, job: AnalysisJob) -> None:
        executor, self._executor = self._executor, None
        if executor is None:
            raise RuntimeError("Резерв уже использован")
        executor._commit_job(job)

    def release(self) -> None:
        executor, self._executor = self._executor, None
        if executor is not None:
            executor._release_reservation()

class JobExecutor:
    def __init__(
        self,
        handler: JobHandler,
        lifecycle: JobLifecycle,
        *,
        concurrency_limit: int,
        queue_limit: int,
        job_timeout: float,
    ) -> None:
        if concurrency_limit < 1:
            raise ValueError("concurrency_limit должен быть >= 1")
        if queue_limit < 1:
            raise ValueError("queue_limit должен быть >= 1")
        if job_timeout <= 0:
            raise ValueError("job_timeout должен быть > 0")

        self._handler = handler
        self._lifecycle = lifecycle
        self.concurrency_limit = concurrency_limit
        self.queue_limit = queue_limit
        self.job_timeout = job_timeout

        self._pending: deque[AnalysisJob] = deque()
        self._reserved = 0
        self._running_tasks: dict[str, asyncio.Task[None] | None] = {}
        self._active_runner_tasks: dict[str, asyncio.Task[Any]] = {}
        self._finished_events: dict[str, asyncio.Event] = {}
        self._cancel_requested: set[str] = set()
        self._wakeup = asyncio.Event()
        self._workers: list[asyncio.Task[None]] = []
        self._started = False
        self._closed = False

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    @property
    def running_count(self) -> int:
        return sum(1 for t in self._running_tasks.values() if t is None or not t.done())

    @property
    def reserved_count(self) -> int:
        return self._reserved

    @property
    def free_queue_slots(self) -> int:
        return max(0, self.queue_limit - len(self._pending) - self._reserved)

    @property
    def closed(self) -> bool:
        return self._closed

    def start(self) -> None:
        if self._started:
            raise RuntimeError("Исполнитель уже запущен")
        if self._closed:
            raise ExecutorClosedError("Остановленный исполнитель нельзя перезапустить")
        self._started = True
        self._workers = [
            asyncio.create_task(self._worker_loop(), name=f"job-worker-{idx}")
            for idx in range(self.concurrency_limit)
        ]

    async def stop(self) -> None:
        """
        Останавливает приём новых задач, прерывает выполняющиеся и дожидается завершения
        всех рабочих задач без оставления неуправляемых корутин.
        """
        self._closed = True
        self._pending.clear()
        self._wakeup.set()

        inner_tasks = [t for t in self._running_tasks.values() if t is not None and not t.done()]
        for t in inner_tasks:
            t.cancel()

        runner_tasks = [t for t in self._active_runner_tasks.values() if not t.done()]
        for t in runner_tasks:
            t.cancel()

        all_active = [*inner_tasks, *runner_tasks]
        if all_active:
            await asyncio.gather(*all_active, return_exceptions=True)

        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
            self._workers.clear()

    def reserve(self) -> Reservation:
        if self._closed or not self._started:
            raise ExecutorClosedError("Исполнитель не запущен или уже остановлен")
        if len(self._pending) + self._reserved >= self.queue_limit:
            raise QueueFullError(f"Очередь заполнена (queue_limit={self.queue_limit})")
        self._reserved += 1
        return Reservation(self)

    def _release_reservation(self) -> None:
        if self._reserved > 0:
            self._reserved -= 1

    def _commit_job(self, job: AnalysisJob) -> None:
        if self._reserved > 0:
            self._reserved -= 1
        if self._closed:
            return
        self._pending.append(job)
        self._wakeup.set()

    def cancel_pending(self, job_id: str) -> bool:
        """Удаляет задание из очереди до старта; возвращает True, если оно было в очереди"""
        for idx, item in enumerate(self._pending):
            if item.job_id == job_id:
                del self._pending[idx]
                return True
        return False

    async def cancel_running(self, job_id: str) -> bool:
        """Отменяет выполняющееся задание и ждёт фиксации его статуса"""
        finished = self._finished_events.get(job_id)
        runner_task = self._active_runner_tasks.get(job_id)
        if finished is None or runner_task is None:
            return False
        self._cancel_requested.add(job_id)
        inner_task = self._running_tasks.get(job_id)
        if inner_task is not None and not inner_task.done():
            inner_task.cancel()
        elif not runner_task.done():
            runner_task.cancel()
        await finished.wait()
        return True

    async def _worker_loop(self) -> None:
        try:
            while True:
                while not self._pending:
                    if self._closed:
                        return
                    self._wakeup.clear()
                    if not self._pending and not self._closed:
                        await self._wakeup.wait()
                if self._closed:
                    return
                job = self._pending.popleft()
                await self._run_job(job)
        except asyncio.CancelledError:
            raise

    async def _run_job(self, job: AnalysisJob) -> None:
        finished = asyncio.Event()
        self._finished_events[job.job_id] = finished
        self._running_tasks[job.job_id] = None
        current_runner = asyncio.current_task()
        if current_runner is not None:
            self._active_runner_tasks[job.job_id] = current_runner

        task: asyncio.Task[None] | None = None
        try:
            if job.job_id in self._cancel_requested:
                await self._safe_call(
                    self._lifecycle.on_cancelled(
                        job, ERROR_CANCELLED, "Задание отменено до старта"
                    )
                )
                return

            try:
                allowed = await self._safe_call(self._lifecycle.on_started(job))
            except asyncio.CancelledError:
                await self._safe_call(
                    self._lifecycle.on_cancelled(
                        job, ERROR_CANCELLED, "Задание отменено во время старта"
                    )
                )
                raise

            if not allowed:
                return

            if job.job_id in self._cancel_requested:
                await self._safe_call(
                    self._lifecycle.on_cancelled(
                        job, ERROR_CANCELLED, "Задание отменено до запуска обработчика"
                    )
                )
                return

            task = asyncio.create_task(self._execute_with_timeout(job), name=f"job-{job.job_id}")
            self._running_tasks[job.job_id] = task
            try:
                await task
            except asyncio.CancelledError:
                was_requested = job.job_id in self._cancel_requested
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                if was_requested:
                    await self._safe_call(
                        self._lifecycle.on_cancelled(
                            job, ERROR_CANCELLED, "Задание отменено во время выполнения"
                        )
                    )
                else:
                    await self._safe_call(
                        self._lifecycle.on_interrupted(
                            job, ERROR_INTERRUPTED, "Задание прервано при остановке исполнителя"
                        )
                    )
                current = asyncio.current_task()
                if current is not None and current.cancelling() > 0:
                    raise
        finally:
            self._active_runner_tasks.pop(job.job_id, None)
            self._running_tasks.pop(job.job_id, None)
            self._cancel_requested.discard(job.job_id)
            self._finished_events.pop(job.job_id, None)
            finished.set()
            if not self._closed:
                await self._safe_call(self._lifecycle.on_idle())

    async def _execute_with_timeout(self, job: AnalysisJob) -> None:
        try:
            async with asyncio.timeout(self.job_timeout):
                result = await self._handler(job)
        except TimeoutError:
            await self._safe_call(
                self._lifecycle.on_timed_out(
                    job,
                    ERROR_TIMEOUT,
                    f"Превышен тайм-аут выполнения ({self.job_timeout} с)",
                )
            )
            return
        except asyncio.CancelledError:
            raise
        except AnalysisFailure as exc:
            await self._safe_call(
                self._lifecycle.on_failed(job, ERROR_ANALYSIS, exc.message)
            )
            return
        except Exception as exc:
            logger.exception("Непредвиденная ошибка при выполнении задания %s", job.job_id)
            await self._safe_call(
                self._lifecycle.on_failed(
                    job,
                    ERROR_INTERNAL,
                    f"Внутренняя ошибка: {type(exc).__name__}",
                )
            )
            return

        await self._safe_call(self._lifecycle.on_succeeded(job, result))

    @staticmethod
    async def _safe_call[T](awaitable: Awaitable[T]) -> T | None:
        try:
            return await awaitable
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка при обработке перехода статуса задания")
            return None