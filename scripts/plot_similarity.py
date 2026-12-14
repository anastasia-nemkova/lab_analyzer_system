import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parent.parent
IMAGES = ROOT / "docs" / "images"
MODES = ["full", "index", "pruned-0.5", "pruned-0.2"]


def save(name: str) -> None:
    plt.tight_layout()
    plt.savefig(IMAGES / name, dpi=200)
    plt.close()


def main() -> None:
    IMAGES.mkdir(parents=True, exist_ok=True)
    experiments = ROOT / "experiments"
    quality = json.loads((experiments / "similarity_report.json").read_text(encoding="utf-8"))
    results = json.loads((experiments / "benchmark.json").read_text(encoding="utf-8"))["results"]
    sizes = [str(r["records"]) for r in results]
    width = 0.18

    labels = [
        f"{v['method']}\n{'без шаблона' if v['exclude_template'] else 'с шаблоном'}"
        for v in quality["variants"]
    ]
    plt.figure(figsize=(10, 6))
    for offset, key in enumerate(["precision", "recall", "f1", "recall_all_positives"]):
        values = [v["eval"][key] or 0.0 for v in quality["variants"]]
        plt.bar([i + (offset - 1.5) * width for i in range(len(labels))], values, width, label=key)
    plt.xticks(range(len(labels)), labels)
    plt.title("Качество на наборе оценки (eval)")
    plt.ylim(0, 1.25)
    plt.legend(ncol=2)
    save("similarity_quality.png")

    for key, title, ylabel, filename in [
        ("seconds_median", "Время 50 холодных запросов top-k", "Время (с)", "similarity_time.png"),
        ("candidate_recall", "Candidate recall", "Доля", "similarity_recall.png"),
    ]:
        plt.figure(figsize=(10, 6))
        for offset, mode in enumerate(MODES):
            values = [r["modes"][mode][key] or 0.0 for r in results]
            x = [i + (offset - 1.5) * width for i in range(len(sizes))]
            plt.bar(x, values, width, label=mode)
        plt.xticks(range(len(sizes)), sizes)
        plt.xlabel("Количество записей (N)")
        plt.ylabel(ylabel)
        plt.title(title)
        plt.legend()
        save(filename)


if __name__ == "__main__":
    main()