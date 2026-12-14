"""cProfile запросов top-k на синтетическом корпусе"""

from __future__ import annotations

import cProfile
import pstats
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from benchmark_similarity import ROOT, build, run_cold_queries, synthetic, write_corpus  # noqa: E402

from lab_analyzer.config import load_similarity_config  # noqa: E402


def main() -> None:
    config = load_similarity_config(ROOT / "data/config.json")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "load.jsonl"
        write_corpus(path, synthetic(1000, 42))
        service = build(path, config)

    profiler = cProfile.Profile()
    profiler.runcall(run_cold_queries, service, [f"load-{i:05d}" for i in range(20)], "full")
    pstats.Stats(profiler).strip_dirs().sort_stats("tottime").print_stats(8)


if __name__ == "__main__":
    main()