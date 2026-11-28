"""
Измерение эффекта углублений траектории Backend.
"""

import json
import statistics
import sys
import tracemalloc
from dataclasses import dataclass, replace
from pathlib import Path
from time import perf_counter
from typing import Any

from lab_analyzer.app import build_application, default_registry
from lab_analyzer.config import DEFAULT_CONFIG
from lab_analyzer.errors import AnalysisFailure, ConfigError
from lab_analyzer.models import AIDeclaration, Submission
from lab_analyzer.parsing import decode_json, parse_submission
from lab_analyzer.repositories import InMemorySubmissionRepository
from lab_analyzer.services import AnalysisService, SubmissionService
from lab_analyzer.sources import JSONLSource

ROOT = Path(__file__).resolve().parent.parent
BASE: dict[str, Any] = json.loads(
    (ROOT / "data" / "submissions.jsonl").read_text(encoding="utf-8").splitlines()[0]
)


def median_time(fn, repeat: int = 5) -> float:  # type: ignore[no-untyped-def]
    samples = []
    for _ in range(repeat):
        start = perf_counter()
        fn()
        samples.append(perf_counter() - start)
    return statistics.median(samples)


def peak_kib(fn) -> float:  # type: ignore[no-untyped-def]
    tracemalloc.start()
    fn()
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return peak / 1024


def current_kib(fn) -> float:  # type: ignore[no-untyped-def]
    tracemalloc.start()
    keep = fn()
    current, _ = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    del keep
    return current / 1024


# ---- 1. slots ------------------------------------------------------------------------
@dataclass(frozen=True)
class PlainDeclaration:
    used: bool
    tool: str | None
    purpose: str | None
    verified_by_student: bool


@dataclass(frozen=True)
class PlainSubmission:
    schema_version: int
    submission_id: str
    student_id: str
    assignment_id: str
    submitted_at: str
    text: str
    code: str
    template_id: str | None
    ai_declaration: PlainDeclaration


def make_slots(n: int) -> list[Submission]:
    decl = AIDeclaration(False, None, None, True)
    return [Submission(1, f"s{i}", "st", "a", "t", "x", "y", None, decl) for i in range(n)]


def make_plain(n: int) -> list[PlainSubmission]:
    decl = PlainDeclaration(False, None, None, True)
    return [PlainSubmission(1, f"s{i}", "st", "a", "t", "x", "y", None, decl) for i in range(n)]


# ---- 2. однократная валидация -------------------------------------------------------------
def payloads(n: int) -> list[dict[str, Any]]:
    result = []
    for i in range(n):
        item = json.loads(json.dumps(BASE))
        item["submission_id"] = f"p-{i}"
        result.append(item)
    return result


# ---- 4. fail-fast конфигурации ----------------------------------------------------------
BAD_CONFIG = replace(DEFAULT_CONFIG, analyzers=("length", "template", "ghost"))


def fail_fast(data: list[dict[str, Any]]) -> tuple[float, int, int]:
    """Сборка с проверкой: ошибка конфигурации выбрасывается до любой обработки данных."""
    start = perf_counter()
    try:
        build_application(BAD_CONFIG)
    except ConfigError:
        elapsed = perf_counter() - start
        return elapsed, 0, 0
    raise AssertionError("конфигурация должна быть отклонена")


def lazy(data: list[dict[str, Any]]) -> tuple[float, int, int]:
    """Имена анализаторов проверяются только при первом запуске."""
    start = perf_counter()
    repo = InMemorySubmissionRepository()
    accepted = SubmissionService(repo)
    analysis = AnalysisService(repo, default_registry())
    for raw in data:
        accepted.accept(raw)
    context = BAD_CONFIG.context()
    reports = 0
    try:
        for raw in data:
            for name in BAD_CONFIG.analyzers:
                analysis.run(raw["submission_id"], name, context)
                reports += 1
    except AnalysisFailure:
        return perf_counter() - start, len(repo), reports
    raise AssertionError("ошибка должна проявиться при первом запросе")


def report_fail_fast(data: list[dict[str, Any]]) -> None:
    t_fast = median_time(lambda: fail_fast(data))
    t_lazy = median_time(lambda: lazy(data))
    _, done_fast, reports_fast = fail_fast(data)
    _, done_lazy, reports_lazy = lazy(data)

    def build_checked() -> None:
        for _ in range(2000):
            build_application()

    def build_unchecked() -> None:
        registry = default_registry()
        for _ in range(2000):
            repo = InMemorySubmissionRepository()
            SubmissionService(repo)
            AnalysisService(repo, registry)

    c_checked = median_time(build_checked) / 2000
    c_unchecked = median_time(build_unchecked) / 2000

    print("4) fail-fast: проверка конфигурации при сборке против проверки при первом запросе")
    print(f"   конфигурация с неизвестным анализатором, {len(data)} сдач в файле")
    print(f"   fail-fast : ошибка через {t_fast * 1e6:9.1f} мкс | принято сдач {done_fast}, "
          f"построено отчётов {reports_fast}")
    print(f"   по месту  : ошибка через {t_lazy * 1000:9.1f} мс  | принято сдач {done_lazy}, "
          f"построено отчётов {reports_lazy}")
    print(f"   цена проверки на корректной конфигурации: {c_checked * 1e6:.1f} мкс на сборку "
          f"(без проверки {c_unchecked * 1e6:.1f} мкс)")


def main() -> None:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 20000
    print(f"N = {n}, Python {sys.version.split()[0]}\n")

    # 1
    mem_slots = current_kib(lambda: make_slots(n))
    mem_plain = current_kib(lambda: make_plain(n))
    t_slots = median_time(lambda: make_slots(n))
    t_plain = median_time(lambda: make_plain(n))
    print("1) slots=True (frozen dataclass)")
    print(f"   память : slots {mem_slots:9.0f} КиБ | без slots {mem_plain:9.0f} КиБ | "
          f"экономия {100 * (1 - mem_slots / mem_plain):4.1f}%")
    print(f"   создание: slots {t_slots * 1000:8.1f} мс | без slots {t_plain * 1000:8.1f} мс\n")

    # 2
    data = payloads(n // 4)
    m = len(data)

    def once() -> None:
        service = SubmissionService(InMemorySubmissionRepository())
        for raw in data:
            service.accept_submission(parse_submission(raw))

    def twice() -> None:
        service = SubmissionService(InMemorySubmissionRepository())
        for raw in data:
            parse_submission(raw)
            service.accept(raw)

    t_once, t_twice = median_time(once), median_time(twice)
    print("2) валидация один раз (accept_submission) против двух (parse + accept)")
    print(f"   {m} сдач: один раз {t_once * 1000:8.1f} мс | дважды {t_twice * 1000:8.1f} мс | "
          f"выигрыш {100 * (1 - t_once / t_twice):4.1f}%\n")

    # 3
    path = ROOT / "data" / ".stream.jsonl"
    path.write_text("".join(json.dumps(p, ensure_ascii=False) + "\n" for p in data), "utf-8")

    def stream_count() -> int:
        count = 0
        with JSONLSource(path).open() as records:
            for record in records:
                count += record.raw is not None
        return count

    def list_count() -> int:
        lines = path.read_text(encoding="utf-8").splitlines()
        parsed = [decode_json(line) for line in lines]
        return len(parsed)

    peak_stream, peak_list = peak_kib(stream_count), peak_kib(list_count)
    path.unlink()
    print("3) потоковое чтение JSONL против чтения всего файла в список")
    print(f"   {m} строк: пик памяти поток {peak_stream:8.0f} КиБ | список {peak_list:8.0f} КиБ | "
          f"разница {peak_list / max(peak_stream, 1):4.1f}x\n")

    report_fail_fast(data)


if __name__ == "__main__":
    main()
