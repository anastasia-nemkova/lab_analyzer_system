"""
Скрипт для запуска замеров и построения графиков для ЛР 1.
Автоматически запускает benchmark.py и measure_deepening.py,
парсит вывод и строит 4 отдельных графика.
"""
import re
import subprocess
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np

BENCHMARK_SCRIPT = Path("scripts/benchmark.py")
DEEPENING_SCRIPT = Path("scripts/measure_deepening.py")
OUTPUT_DIR = Path("docs/images")

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

N_VALUES = [1000, 5000, 10000, 20000]

def collect_benchmark_data():
    data = {"N": [], "ops": {}, "mem_in_memory": [], "mem_jsonl": []}
    
    for n in N_VALUES:
        print(f"Запуск benchmark.py для N={n}...")
        result = subprocess.run(
            ["python", str(BENCHMARK_SCRIPT), str(n)],
            capture_output=True, text=True, check=True
        )
        output = result.stdout
        data["N"].append(n)

        for line in output.split("\n"):
            match = re.search(r"\|\s*(.*?)\s*\|\s*([\d\.]+)\s*мс\s*\|", line)
            if match:
                op_name = match.group(1).strip()
                time_ms = float(match.group(2))
                if op_name not in data["ops"]:
                    data["ops"][op_name] = []
                data["ops"][op_name].append(time_ms)

        mem_in_mem_match = re.search(
            r"пик памяти при импорте InMemorySource:\s*([\d\.]+)\s*МиБ", 
            output
        )
        if mem_in_mem_match:
            data["mem_in_memory"].append(float(mem_in_mem_match.group(1)))

        mem_jsonl_match = re.search(
            r"пик памяти при импорте JSONLSource:\s*([\d\.]+)\s*МиБ", 
            output
        )
        if mem_jsonl_match:
            data["mem_jsonl"].append(float(mem_jsonl_match.group(1)))
            
    return data

def plot_benchmark_results(data):
    fig, ax = plt.subplots(figsize=(14, 7))
    ops_to_plot = [
        "parse_submission (Pydantic)", "submission_hash (SHA-256)",
        "импорт InMemorySource", "импорт JSONLSource", 
        "анализатор length", "анализатор template", "анализатор declaration"
    ]
    colors = plt.cm.tab10.colors 
    
    for i, op in enumerate(ops_to_plot):
        if op in data["ops"]:
            ax.plot(data["N"], data["ops"][op], marker='o', label=op, color=colors[i], linewidth=2)
            
    ax.set_title("Время выполнения ключевых операций", fontsize=14)
    ax.set_xlabel("Количество сдач (N)", fontsize=12)
    ax.set_ylabel("Время (мс)", fontsize=12)
    ax.legend(loc='upper left', bbox_to_anchor=(1.02, 1), fontsize=10)
    ax.grid(True, linestyle='--', alpha=0.7)
    plt.tight_layout(rect=[0, 0, 0.85, 1]) 
    plt.savefig(OUTPUT_DIR / "benchmark_operations.png", dpi=300, bbox_inches='tight')
    plt.close()

def collect_deepening_data():
    data = {
        "N": [],
        "slots_mem_kib": [], "plain_mem_kib": [],
        "validate_once_ms": [], "validate_twice_ms": [],
        "stream_peak_kib": [], "list_peak_kib": [],
    }

    for n in N_VALUES:
        print(f"Запуск measure_deepening.py для N={n}...")
        result = subprocess.run(
            ["python", str(DEEPENING_SCRIPT), str(n)],
            capture_output=True, text=True, check=True
        )
        output = result.stdout
        data["N"].append(n)

        mem_match = re.search(
            r"память\s*:\s*slots\s+([\d\.]+)\s+КиБ\s*\|\s*без\s+slots\s+([\d\.]+)\s+КиБ", 
            output
        )
        if mem_match:
            data["slots_mem_kib"].append(float(mem_match.group(1)))
            data["plain_mem_kib"].append(float(mem_match.group(2)))

        val_match = re.search(
            r"один раз\s+([\d\.]+)\s+мс\s*\|\s*дважды\s+([\d\.]+)\s+мс", 
            output
        )
        if val_match:
            data["validate_once_ms"].append(float(val_match.group(1)))
            data["validate_twice_ms"].append(float(val_match.group(2)))

        stream_match = re.search(
            r"пик памяти поток\s+([\d\.]+)\s+КиБ\s*\|\s*список\s+([\d\.]+)\s+КиБ", 
            output
        )
        if stream_match:
            data["stream_peak_kib"].append(float(stream_match.group(1)))
            data["list_peak_kib"].append(float(stream_match.group(2)))

    return data

def plot_slots_memory(data):
    fig, ax = plt.subplots(figsize=(10, 6))
    x = np.arange(len(data["N"]))
    width = 0.35
    ax.bar(x - width/2, data["slots_mem_kib"], width, label="slots=True", color="#2ca02c")
    ax.bar(x + width/2, data["plain_mem_kib"], width, label="без slots", color="#d62728")
    ax.set_xlabel("Количество сдач (N)")
    ax.set_ylabel("Память (КиБ)")
    ax.set_title("1) Эффект slots=True: потребление памяти")
    ax.set_xticks(x)
    ax.set_xticklabels(data["N"])
    ax.legend()
    ax.grid(axis="y", linestyle="--", alpha=0.5)
    plt.tight_layout()
    plt.savefig(OUTPUT_DIR / "deepening_slots_memory.png", dpi=300, bbox_inches="tight")
    plt.close()

def plot_validation_time(data):
    fig, ax = plt.subplots(figsize=(10, 6))
    x = np.arange(len(data["N"]))
    width = 0.35
    m = [n_val // 4 for n_val in data["N"]]
    ax.bar(
        x - width/2, 
        data["validate_once_ms"], 
        width, 
        label="Один раз (accept_submission)", 
        color="#1f77b4"
    )
    ax.bar(
        x + width/2,
        data["validate_twice_ms"], 
        width, 
        label="Дважды (parse + accept)", 
        color="#ff7f0e"
    )
    ax.set_xlabel("Количество сдач (N/4)")
    ax.set_ylabel("Время (мс)")
    ax.set_title("2) Однократная vs двойная валидация")
    ax.set_xticks(x)
    ax.set_xticklabels(m)
    ax.legend()
    ax.grid(axis="y", linestyle="--", alpha=0.5)
    plt.tight_layout()
    plt.savefig(OUTPUT_DIR / "deepening_validation_time.png", dpi=300, bbox_inches="tight")
    plt.close()

def plot_streaming_memory(data):
    fig, ax = plt.subplots(figsize=(10, 6))
    m = [n_val // 4 for n_val in data["N"]]
    ax.plot(
        m, 
        data["stream_peak_kib"], 
        marker="o", 
        label="Поток (JSONLSource)", 
        color="#2ca02c", 
        linewidth=2,
        markersize=8
    )
    ax.plot(
        m, 
        data["list_peak_kib"], 
        marker="s", 
        label="Список (read_text)", 
        color="#d62728", 
        linewidth=2, 
        markersize=8
    )
    ax.set_xlabel("Количество строк (N/4)")
    ax.set_ylabel("Пик памяти (КиБ)")
    ax.set_title("3) Потоковое чтение vs чтение в список")
    ax.set_yscale("log")
    ax.legend()
    ax.grid(which="both", linestyle="--", alpha=0.5)
    plt.tight_layout()
    plt.savefig(OUTPUT_DIR / "deepening_streaming_memory.png", dpi=300, bbox_inches="tight")
    plt.close()

if __name__ == "__main__":    
    if BENCHMARK_SCRIPT.exists():
        bench_data = collect_benchmark_data()
        plot_benchmark_results(bench_data)
    else:
        print(f"Файл {BENCHMARK_SCRIPT} не найден")

    if DEEPENING_SCRIPT.exists():
        data = collect_deepening_data()
        plot_slots_memory(data)
        plot_validation_time(data)
        plot_streaming_memory(data)
    else:
        print(f"Файл {DEEPENING_SCRIPT} не найден")
        
    print(f"\nГрафики сохранены в папку: {OUTPUT_DIR.resolve()}")