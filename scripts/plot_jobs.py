import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parent.parent
MODES = ["direct", "sequential", "threads-4", "threads-8", "processes-4"]


def main() -> None:
    data = json.loads((ROOT / "results/benchmark.json").read_text("utf-8"))
    (ROOT / "docs/images").mkdir(parents=True, exist_ok=True)
    databases = sorted({r["db"] for r in data["results"]})
    titles = [("io", "Ожидание ввода-вывода (50 мс)"), ("cpu", "Вычисления (≈40 мс CPU)")]
    for workload, title in titles:
        plt.figure(figsize=(10, 6))
        width = 0.8 / len(databases)
        for offset, db in enumerate(databases):
            values = [
                next(r["throughput"] for r in data["results"]
                     if r["db"] == db and r["workload"] == workload and r["mode"] == mode)
                for mode in MODES
            ]
            plt.bar([i + offset * width for i in range(len(MODES))], values, width, label=db)
        plt.xticks([i + width * (len(databases) - 1) / 2 for i in range(len(MODES))], MODES)
        plt.ylabel("Заданий в секунду")
        plt.title(f"{title}: пропускная способность, {data['jobs']} заданий")
        plt.legend()
        plt.tight_layout()
        plt.savefig(ROOT / "docs/images" / f"throughput_{workload}.png", dpi=200)
        plt.close()


if __name__ == "__main__":
    main()
