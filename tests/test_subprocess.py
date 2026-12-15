"""Тесты SubprocessBackend: эквивалентность, отмена, тайм-аут и отсутствие зомби"""

import asyncio
import os

import pytest

from lab_analyzer.config import DEFAULT_CONFIG
from lab_analyzer.errors import AnalysisFailure
from lab_analyzer.jobs.backends import SubprocessBackend, ThreadBackend
from lab_analyzer.jobs.models import JobStatus
from lab_analyzer.jobs.registries import extended_registry
from tests.conftest import ServiceFactory, make_submission

pytestmark = pytest.mark.anyio

REGISTRY_PATH = "lab_analyzer.jobs.registries:extended_registry"
CONTEXT = DEFAULT_CONFIG.context()


async def test_subprocess_matches_thread_backend() -> None:
    sub = make_submission("sub-proc", text="1000")
    sub_backend = SubprocessBackend(REGISTRY_PATH)
    thread_backend = ThreadBackend(extended_registry(), max_workers=1, shutdown_grace=1.0)
    try:
        proc_report = await sub_backend.run(sub, "busy", CONTEXT)
        thr_report = await thread_backend.run(sub, "busy", CONTEXT)
        assert proc_report.findings == thr_report.findings
        assert proc_report.submission_hash == thr_report.submission_hash
        assert sub_backend.active_processes == 0
    finally:
        await sub_backend.close()
        await thread_backend.close()


async def test_subprocess_adapter_error_raises_analysis_failure() -> None:
    sub = make_submission("sub-boom")
    backend = SubprocessBackend(REGISTRY_PATH)
    try:
        with pytest.raises(AnalysisFailure, match="boom"):
            await backend.run(sub, "boom", CONTEXT)
        assert backend.active_processes == 0
    finally:
        await backend.close()


async def test_subprocess_timeout_terminates_child() -> None:
    sub = make_submission("sub-hang")
    backend = SubprocessBackend(REGISTRY_PATH)
    try:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(1.0):
                await backend.run(sub, "hang", CONTEXT)
        assert backend.active_processes == 0
    finally:
        await backend.close()


async def test_subprocess_cancellation_propagates_and_kills_child() -> None:
    sub = make_submission("sub-cancel")
    backend = SubprocessBackend(REGISTRY_PATH)
    task = asyncio.create_task(backend.run(sub, "hang", CONTEXT))
    try:
        for _ in range(100_000):
            if backend.active_processes > 0:
                break
            await asyncio.sleep(0)
        assert backend.active_processes == 1
        pid = next(iter(backend._processes)).pid

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert backend.active_processes == 0
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        await backend.close()


async def test_service_timeout_with_subprocess_backend(make_service: ServiceFactory) -> None:
    backend = SubprocessBackend(REGISTRY_PATH)
    service = await make_service(
        extended_registry(),
        concurrency=1,
        timeout=1.5,
        backend=backend,
    )
    await service.register_submission(make_submission("s-proc-timeout"))
    job = (await service.submit_job("s-proc-timeout", "hang")).job
    done = await service.wait_for_terminal(job.job_id, timeout=15.0)
    assert done.status is JobStatus.TIMED_OUT
    assert backend.active_processes == 0