"""
Замеры: последовательный и конкурентный режимы на одном наборе заданий.

Модель нагрузки: N заданий, у каждого десятого анализатор boom завершается ошибкой.
  io  — блокирующее ожидание text секунд (модель вызова внешнего сервиса);
  cpu — вычисления на чистом Python, text итераций.
Время считается от постановки первого задания до терминального статуса последнего
(постановка, БД, анализ, запись отчёта). Режимы запускаются на одном процессе.
"""

import argparse
import asyncio
import contextlib
import json
import os
import platform
import statistics
import tempfile
from pathlib import Path
from time import perf_counter
from typing import Any

from lab_analyzer.config import DEFAULT_CONFIG
from lab_analyzer.errors import AnalysisFailure
from lab_analyzer.jobs.backends import (
    AnalysisBackend,
    SubprocessBackend,
    ThreadBackend,
    analyze_sync,
)
from lab_analyzer.jobs.models import JobStatus
from lab_analyzer.jobs.registries import extended_registry
from lab_analyzer.jobs.service import JobService
from lab_analyzer.parsing import parse_submission
from lab_analyzer.storage.database import create_schema, drop_schema, make_engine, make_sessions

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = "lab_analyzer.jobs.registries:extended_registry"
WORKLOADS = {"io": ("sleep", "0.05"), "cpu": ("busy", "800000")}
MODES: list[tuple[str, str, int]] = [
    ("sequential", "thread", 1),
    ("threads-4", "thread", 4),
    ("threads-8", "thread", 8),
    ("processes-4", "subprocess", 4),
]


def raw(submission_id: str, text: str) -> dict[str, Any]:
    return {
        "schema_version": 1, "submission_id": submission_id, "student_id": "bench-student",
        "assignment_id": "assignment-01", "submitted_at": "2026-10-01T10:00:00+03:00",
        "text": text, "code": "x = 1\n", "template_id": None,
        "ai_declaration": {"used": False, "tool": None, "purpose": None,
                           "verified_by_student": True},
    }


def make_backend(kind: str, limit: int) -> AnalysisBackend:
    if kind == "thread":
        return ThreadBackend(extended_registry(), limit)
    return SubprocessBackend(REGISTRY)


async def run_once(url: str, workload: str, kind: str, limit: int, n: int) -> dict[str, Any]:
    analyzer, parameter = WORKLOADS[workload]
    engine = make_engine(url)
    await drop_schema(engine)
    await create_schema(engine)
    service = JobService(
        make_sessions(engine), extended_registry(), DEFAULT_CONFIG.context(),
        make_backend(kind, limit), concurrency_limit=limit, queue_limit=n, job_timeout=120.0,
    )
    await service.start()
    rows = []
    for i in range(n):
        await service.accept_submission(
            parse_submission(raw(f"b{i}", parameter))
        )
        rows.append(await service.get_submission(f"b{i}"))

    started = perf_counter()
    jobs = []
    for i, row in enumerate(rows):
        name = "boom" if i % 10 == 9 else analyzer
        jobs.append((await service.start_analysis(row, name, "bench", f"k{i}")).job)
    done = [await service.wait_finished(job.job_id, timeout=300) for job in jobs]
    wall = perf_counter() - started
    await service.stop()
    await drop_schema(engine)
    await engine.dispose()
    return {
        "wall": wall,
        "succeeded": sum(j.status is JobStatus.SUCCEEDED for j in done),
        "errors": sum(j.status is not JobStatus.SUCCEEDED for j in done),
    }


def direct_baseline(workload: str, n: int) -> float:
    """Те же анализы подряд без БД и исполнителя: стоимость самих вычислений"""
    analyzer, parameter = WORKLOADS[workload]
    registry = extended_registry()
    context = DEFAULT_CONFIG.context()
    items = [parse_submission(raw(f"b{i}", parameter)) for i in range(n)]
    started = perf_counter()
    for i, item in enumerate(items):
        with contextlib.suppress(AnalysisFailure):
            analyze_sync(registry, item, "boom" if i % 10 == 9 else analyzer, context)
    return perf_counter() - started


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", action="append", default=None)
    parser.add_argument("--jobs", type=int, default=60)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path, default=ROOT / "results/benchmark.json")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        urls = args.db or [f"sqlite+aiosqlite:///{tmp}/bench.db"]
        report: dict[str, Any] = {
            "environment": {"python": platform.python_version(), "platform": platform.platform(),
                            "cpu_count": os.cpu_count()},
            "jobs": args.jobs, "repeats": args.repeats, "failing_every": 10, "results": [],
        }
        for url in urls:
            db = url.split("+")[0].split(":")[0]
            for workload in WORKLOADS:
                base = statistics.median(direct_baseline(workload, args.jobs) for _ in range(3))
                report["results"].append({"db": db, "workload": workload, "mode": "direct",
                                          "wall": base, "throughput": args.jobs / base,
                                          "errors": args.jobs // 10, "limit": 1})
                print(f"{db:<10} {workload:<4} {'direct':<12} {base:7.2f} с  "
                      f"{args.jobs / base:6.1f} задан/с")
                for mode, kind, limit in MODES:
                    runs = [await run_once(url, workload, kind, limit, args.jobs)
                            for _ in range(args.repeats)]
                    wall = statistics.median(r["wall"] for r in runs)
                    row = {"db": db, "workload": workload, "mode": mode, "limit": limit,
                           "wall": wall, "throughput": args.jobs / wall,
                           "errors": runs[0]["errors"], "succeeded": runs[0]["succeeded"],
                           "walls": [round(r["wall"], 3) for r in runs]}
                    report["results"].append(row)
                    print(f"{db:<10} {workload:<4} {mode:<12} {wall:7.2f} с  "
                          f"{args.jobs / wall:6.1f} задан/с  ошибок {row['errors']}")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", "utf-8")


if __name__ == "__main__":
    asyncio.run(main())
