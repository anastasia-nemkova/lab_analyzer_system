"""
Нагрузочные замеры масштабируемости и памяти на синтетическом корпусе (100, 1000, 5000)
"""
import argparse
import json
import platform
import random
import resource
import statistics
import tempfile
import tracemalloc
from collections.abc import Callable
from pathlib import Path
from time import perf_counter
from typing import Any

from lab_analyzer.config import SimilarityConfig, load_similarity_config
from lab_analyzer.corpus_loader import stream_load_submissions
from lab_analyzer.lru_cache import LRUCache
from lab_analyzer.repositories import InMemorySubmissionRepository
from lab_analyzer.services import SubmissionService
from lab_analyzer.similarity_service import BaselineSimilarityService, SearchMode
from lab_analyzer.sources import JSONLSource

ROOT = Path(__file__).resolve().parent.parent

STATEMENTS = [
    "{a} = {b} + {k}",
    "{a} = {b} * {c}",
    "{a} -= {k}",
    "{a} = len({b})",
    "if {a} > {k}:\n        {b} += 1",
    "for {a} in range({k}):\n        {b} += {a}",
    "while {a} < {k}:\n        {a} *= 2",
    "{a} = sorted({b}, reverse=True)",
    "{a} = [{c} ** 2 for {c} in {b} if {c} % {k}]",
    "{a} = {{{c}: {k} for {c} in {b}}}",
    "{a}.append({b}[-1])",
    "{a} = max({b}, key=abs)",
    "{a} = '-'.join(map(str, {b}))",
    "with open({b}) as {c}:\n        {a} = {c}.read()",
    "try:\n        {a} = int({b})\n    except ValueError:\n        {a} = {k}",
    "assert {a} is not None, 'bad'",
    "{a} = {b} if {b} else {c}",
    "{a}, {b} = {b}, {a}",
    "{a} = sum(zip({b}, {c}), ())",
    "del {a}[{k}:]",
    "{a} = lambda {c}: {c} // {k}",
    "{a} |= set({b}) - {{{k}}}",
    "print(f'{{{a}!r}} {{{b}:>{k}}}')",
    "{a} = not {b} and {c} or {k}",
]
NAMES = ["x", "y", "z", "data", "item", "acc", "res", "tmp", "val", "buf", "seq", "node"]


def synthetic(size: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    sources: list[str] = []
    for _ in range(size):
        body: list[str] = []
        for statement in rng.choices(STATEMENTS, k=rng.randint(3, 8)):
            a, b, c = rng.sample(NAMES, 3)
            body.append("    " + statement.format(a=a, b=b, c=c, k=rng.randint(1, 99)))
        sources.append("def solve(x):\n" + "\n".join(body) + "\n    return x\n")
    return sources


def write_corpus(path: Path, sources: list[str]) -> None:
    with path.open("w", encoding="utf-8") as stream:
        for i, code in enumerate(sources):
            record = {
                "schema_version": 1,
                "submission_id": f"load-{i:05d}",
                "student_id": f"student-{i}",
                "assignment_id": "load",
                "submitted_at": "2026-10-01T10:00:00+03:00",
                "text": "",
                "code": code,
                "template_id": None,
                "ai_declaration": {
                    "used": False,
                    "tool": None,
                    "purpose": None,
                    "verified_by_student": True,
                },
            }
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")


def build(path: Path, config: SimilarityConfig) -> BaselineSimilarityService:
    repository = InMemorySubmissionRepository()
    service = BaselineSimilarityService(repository, config, cache_size=10_000)
    stream_load_submissions(JSONLSource(path), SubmissionService(repository), service)
    return service


def median_time(action: Callable[[], Any], repeats: int) -> tuple[float, Any]:
    runs: list[float] = []
    result: Any = None
    for _ in range(repeats):
        started = perf_counter()
        result = action()
        runs.append(perf_counter() - started)
    return statistics.median(runs), result


def run_cold_queries(
        service: BaselineSimilarityService, 
        ids: list[str], mode: SearchMode
    ) -> list[Any]:
    # Сбрасываем кеши, чтобы измерить холодный проход
    service.pair_cache = LRUCache(10_000)
    service.top_cache = LRUCache(10_000)
    return [service.top_k(sub_id, mode=mode) for sub_id in ids]


def run_warm_queries(service: BaselineSimilarityService, ids: list[str], mode: SearchMode) -> float:
    # Предварительно прогреваем кеш и измеряем повторное обращение
    for sub_id in ids:
        service.top_k(sub_id, mode=mode)
    started = perf_counter()
    for sub_id in ids:
        service.top_k(sub_id, mode=mode)
    return perf_counter() - started


def recall(reference: list[set[str]], found: list[set[str]]) -> float | None:
    total = sum(len(r) for r in reference)
    if total == 0:
        return None
    matched = sum(len(r & f) for r, f in zip(reference, found, strict=True))
    return matched / total


def peak_rss_bytes() -> int:
    rss_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(rss_kib * 1024)


def measure(size: int, config: SimilarityConfig, args: argparse.Namespace) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "load.jsonl"
        write_corpus(path, synthetic(size, args.seed))

        build_time, service = median_time(lambda: build(path, config), args.repeats)
        peaks: list[int] = []
        for _ in range(args.repeats):
            tracemalloc.start()
            kept = build(path, config)
            _, peak = tracemalloc.get_traced_memory()
            peaks.append(peak)
            tracemalloc.stop()
            del kept

    rng = random.Random(args.seed)
    query_ids = rng.sample([f"load-{i:05d}" for i in range(size)], min(args.queries, size))

    # Эталон: все межстуденческие кандидаты полного перебора со score >= review_threshold
    reference: list[set[str]] = []
    for sub_id in query_ids:
        ref_set: set[str] = set()
        for other in service.index.group("load"):
            if other.submission_id == sub_id:
                continue
            pair = service.compare_pair(sub_id, other.submission_id)
            if pair.score is not None and pair.score >= config.review_threshold:
                ref_set.add(other.submission_id)
        reference.append(ref_set)

    modes_report: dict[str, Any] = {}
    full_top: list[set[str]] = []
    variants: list[tuple[str, SearchMode, float | None]] = [
        ("full", "full", None),
        ("index", "index", None),
        ("pruned-0.5", "pruned", 0.5),
        ("pruned-0.2", "pruned", 0.2),
    ]

    for label, mode, ratio in variants:
        if ratio is not None:
            service._max_posting_ratio = ratio

        cold_seconds, answers = median_time(
            lambda m=mode: run_cold_queries(service, query_ids, m),
            args.repeats,
        )
        warm_seconds = run_warm_queries(service, query_ids, mode)

        top_sets = [{hit.right_id for hit in ans.hits} for ans in answers]
        if label == "full":
            full_top = top_sets

        cand_sets: list[set[str]] = []
        for sub_id in query_ids:
            doc = service.index.get(sub_id)
            assert doc is not None
            if mode == "full":
                cand_sets.append({d.submission_id for d in service.index.group("load")} - {sub_id})
            else:
                cand_sets.append(service.index.candidates(doc, max_posting_ratio=ratio))

        modes_report[label] = {
            "seconds_median": cold_seconds,
            "warm_seconds": warm_seconds,
            "comparisons": sum(ans.compared for ans in answers),
            "candidate_recall": recall(reference, cand_sets),
            "top_k_recall": recall(full_top, top_sets),
        }

    base_seconds = modes_report["full"]["seconds_median"]
    for stats in modes_report.values():
        if stats["seconds_median"] > 0:
            stats["speedup"] = base_seconds / stats["seconds_median"]
        else:
            stats["speedup"] = None

    target_doc = service.index.get(query_ids[0])
    assert target_doc is not None

    def update_one() -> None:
        service.index.remove(target_doc.submission_id)
        service.index.upsert(target_doc)

    update_time, _ = median_time(update_one, args.repeats)
    return {
        "records": size,
        "all_pairs": size * (size - 1) // 2,
        "queries": len(query_ids),
        "build_seconds_median": build_time,
        "python_peak_bytes_median": statistics.median(peaks),
        "peak_rss_bytes": peak_rss_bytes(),
        "update_one_seconds_median": update_time,
        "reference_pairs": sum(len(r) for r in reference),
        "index": service.index.manifest(),
        "modes": modes_report,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Бенчмарк масштабируемости поиска сходства")
    parser.add_argument("--sizes", type=int, nargs="+", default=[100, 1000, 5000])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--queries", type=int, default=50)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--config", type=Path, default=ROOT / "data/config.json")
    parser.add_argument("--output", type=Path, default=ROOT / "experiments/benchmark.json")
    args = parser.parse_args()

    config = load_similarity_config(args.config)
    report: dict[str, Any] = {
        "environment": {
            "python": platform.python_version(),
            "platform": platform.platform(),
        },
        "seed": args.seed,
        "repeats": args.repeats,
        "config": config.model_dump(mode="json"),
        "results": [],
    }

    for size in args.sizes:
        row = measure(size, config, args)
        report["results"].append(row)
        print(
            f"N={size}: построение {row['build_seconds_median']:.3f} с, "
            f"пик tracemalloc {row['python_peak_bytes_median'] / 1024**2:.1f} МиБ, "
            f"RSS {row['peak_rss_bytes'] / 1024**2:.1f} МиБ, "
            f"обновление одной {row['update_one_seconds_median'] * 1000:.3f} мс"
        )
        for name, m in row["modes"].items():
            speedup_str = f"x{m['speedup']:.2f}" if m["speedup"] is not None else "n/a"
            print(
                f"  {name:<11} cold {m['seconds_median'] * 1000:8.1f} мс  "
                f"warm {m['warm_seconds'] * 1000:7.2f} мс  {speedup_str:<7} "
                f"сравнений {m['comparisons']:>7}  "
                f"cand_recall {m['candidate_recall']:.3f}  topk_recall {m['top_k_recall']}"
            )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8"
    )


if __name__ == "__main__":
    main()