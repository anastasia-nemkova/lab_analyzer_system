"""
Замеры: импорт, хеширование и анализаторы на синтетическом корпусе.
"""

import copy
import json
import statistics
import sys
import tracemalloc
from pathlib import Path
from time import perf_counter

from lab_analyzer.app import build_application
from lab_analyzer.hashing import submission_hash
from lab_analyzer.importer import import_source
from lab_analyzer.parsing import parse_submission
from lab_analyzer.sources import InMemorySource, JSONLSource

ROOT = Path(__file__).resolve().parent.parent
CORPUS = ROOT / "data" / "submissions.jsonl"


def synthetic(n: int) -> list[dict[str, object]]:
    base = json.loads(CORPUS.read_text(encoding="utf-8").splitlines()[0])
    items: list[dict[str, object]] = []
    for i in range(n):
        item = copy.deepcopy(base)
        item["submission_id"] = f"bench-{i:06d}"
        item["student_id"] = f"student-{i:06d}"
        items.append(item)
    return items


def timed(fn, repeat: int = 5) -> float:  # type: ignore[no-untyped-def]
    samples = []
    for _ in range(repeat):
        start = perf_counter()
        fn()
        samples.append(perf_counter() - start)
    return statistics.median(samples)


def main() -> None:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 5000
    values = synthetic(n)
    path = ROOT / "data" / ".bench.jsonl"
    path.write_text("".join(json.dumps(v, ensure_ascii=False) + "\n" for v in values), "utf-8")

    parse_t = timed(lambda: [parse_submission(v) for v in values])
    parsed = [parse_submission(v) for v in values]
    hash_t = timed(lambda: [submission_hash(s) for s in parsed])

    def run_import(source_factory):  # type: ignore[no-untyped-def]
        app = build_application()
        import_source(source_factory(), app.submission_service)
        return app

    mem_t = timed(lambda: run_import(lambda: InMemorySource(values)))
    file_t = timed(lambda: run_import(lambda: JSONLSource(path)))

    app = run_import(lambda: InMemorySource(values))
    ids = [s.submission_id for s in parsed]
    analyze_t = {
        name: timed(lambda name=name: [app.analysis_service.run(i, name, app.context) for i in ids])
        for name in app.config.analyzers
    }

    # Замер памяти для InMemorySource
    tracemalloc.start()
    run_import(lambda: InMemorySource(values))
    _, peak_mem_in_memory = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    
    # Замер памяти для JSONLSource
    tracemalloc.start()
    run_import(lambda: JSONLSource(path))
    _, peak_mem_jsonl = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    def row(label: str, seconds: float) -> None:
        print(f"| {label:<27} | {seconds * 1000:9.1f} мс | {seconds / n * 1e6:7.1f} мкс/сдачу |")

    print(f"N = {n} сдач, Python {sys.version.split()[0]}, медиана из 5 запусков")
    row("parse_submission (Pydantic)", parse_t)
    row("submission_hash (SHA-256)", hash_t)
    row("импорт InMemorySource", mem_t)
    row("импорт JSONLSource", file_t)
    for name, t in analyze_t.items():
        row(f"анализатор {name}", t)
    print(f"пик памяти при импорте InMemorySource: {peak_mem_in_memory / 1024 / 1024:.1f} МиБ")
    print(f"пик памяти при импорте JSONLSource: {peak_mem_jsonl / 1024 / 1024:.1f} МиБ")


if __name__ == "__main__":
    main()
