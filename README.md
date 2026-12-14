# Lab Analyzer: Система приема и анализа лабораторных работ

Ядро информационной системы онлайн-школы для приёма, валидации, хранения версий и анализа лабораторных работ, включая baseline-сравнение кода на сходство по токеновым n-граммам. Система реализует конвейер обработки сдач: от парсинга JSON и потокового чтения до сохранения неизменяемых доменных моделей, разрешения коллизий и поиска кандидатов. Код не исполняется, а рассматривается как текстовые данные.

## Возможности

| Область | Что реализовано |
|---|---|
| **Приём сдач** | Строгая валидация, версия схемы, часовой пояс обязателен |
| **Неизменяемость** |  Неизменяемые модели сдач и отчётов; повторная отправка того же ID без изменений даёт `duplicate`, с изменениями — `conflict`; исходные данные не перезаписываются|
| **Устойчивый хеш** | SHA-256 от канонического JSON; не зависящий от порядка ключей и seed процесса|
| **Источники и поток** | `InMemorySource`, `JSONLSource`, `StreamSource` с общим контрактом; потоковая загрузка по записям с обработкой ошибок кодировки и частичным успехом загрузки корпуса сдач|
| **Импорт** | Частичный успех пакетной загрузки с разделением на `accepted`, `duplicate` и `errors` с указанием номеров строк|
| **Анализаторы** | `length`, `template`, `declaration`, `missing-explanation` и `token-similarity`; новые проверки подключаются через регистрацию фабрики без изменения сервиса|
| **Сравнение кода** | Разбор кода как текста без исполнения с построением n-грамм в режимах `token` и `normalized`, исключением шаблонных фрагментов без склейки соседних токенов и без сдвига номеров строк, расчётом меры сходства (`None` при отсутствии данных для оценки) и привязкой фрагментов-свидетельств к строкам исходника|
| **Сервис и top-k** |  Разбор кода как текста без исполнения с построением n-грамм в режимах `token` и `normalized`, исключением шаблонных фрагментов без склейки соседних токенов и без сдвига номеров строк, расчётом меры сходства (`None` при отсутствии данных для оценки) и привязкой фрагментов-свидетельств к строкам исходника|
| **Индексация и кеширование** | Инвертированный индекс с инкрементальным добавлением, обновлением и удалением работ, версионированием состояния от конфигурации и содержимого корпуса, а также ограниченный кеш в памяти с учётом попаданий и промахов для защиты от устаревших ответов|
| **Оценка качества и ошибки** | Разделение данных на части `tune` и `eval` с запретом утечки целых семейств работ между частями, подбор порога на `tune` и однократная проверка на `eval` с отдельным учётом воздержаний (`None`), долей срабатываний и разбором ошибок (`FP`, `FN`, `abstain`) |
| **Масштабируемость и замеры** | Скрипты замеров времени построения индекса, холодного и горячего поиска, обновления одной записи и потребления памяти на корпусах в 100, 1000 и 5000 записей, а также профилирование и построение графиков |
| **Сборка и адаптеры** | Fail-fast валидация конфигурации при сборке, адаптер `accept_payload` (DTO → домен → приём) с отображением ошибок в HTTP-статусы |
| **CLI** | Команды `import` (с флагом `--analyze`), `analyze` и `compare` (с настройкой числа кандидатов, задания и файла конфигурации сходства); выдача JSON в стандартный вывод, журналов в поток ошибок (`-v`) и коды завершения `0`, `1` и `2` |

## Архитектура

```mermaid
---
config:
  flowchart:
    nodeSpacing: 35
    rankSpacing: 45
---
flowchart TB
    subgraph IO["Вход и сборка"]
        SRC["Источники<br/>JSONL · InMemory · Stream"]
        CLI["CLI и адаптеры<br/>import · analyze · compare · HTTP"]
        APP["Сборка и конфиг<br/>build_application() · конфиги"]
    end

    subgraph Core["Ядро приёма сдач"]
        IMP["Загрузка<br/>importer · corpus_loader"]
        SVC["SubmissionService<br/>парсинг · DTO · хеш"]
        REPO[("Хранилище<br/>SubmissionRepository")]
    end

    subgraph Analysis["Анализ и сходство"]
        ASVC["AnalysisService<br/>реестр · плагины · отчёты"]
        SSVC["Сервис сходства<br/>full / index / pruned · кеш"]
        IDX["Индекс и признаки<br/>InvertedIndex · n-граммы"]
        EVAL["Оценка качества<br/>tune / eval · метрики"]
    end

    CLI --> APP
    CLI --> IMP
    CLI --> ASVC
    CLI --> SSVC
    SRC --> IMP
    IMP --> SVC --> REPO
    APP -.-> SVC & ASVC & SSVC
    ASVC --> REPO
    SSVC --> REPO & IDX
    IDX --> EVAL
```

## Конфигурация

Система использует два JSON-конфига с жёсткой проверкой параметров и мгновенным отказом (`fail-fast`) при некорректных значениях на старте:

* **Конфигурация приложения** — задаёт включаемые анализаторы и их параметры (например, лимиты длины или обязательность декларации).
* **Конфигурация сходства** — задаёт размер n-грамм (`n`), режим исключения шаблонов (`exclude_template`), порог проверки (`review_threshold`), лимит фрагментов-свидетельств (`evidence_limit`) и список шаблонов по `assignment_id` и `version`.

```json
{
  "config_version": "1",
  "n": 3,
  "exclude_template": true,
  "review_threshold": 0.3,
  "evidence_limit": 3,
  "templates": [
    {
      "assignment_id": "assignment-01",
      "version": "1",
      "text": "from typing import Iterable\n"
    }
  ]
}
```

## Сборка и запуск

**Требования:** Python 3.12+.

```bash
# 1. Окружение
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\Activate.ps1

# 2. Установка
python -m pip install -e '.[dev]'
```

### Импорт и анализ сдач

```bash
# Импорт учебного корпуса
lab-analyzer import data/submissions.jsonl

# Импорт + запуск всех анализаторов из конфигурации
lab-analyzer import data/submissions.jsonl --analyze --config data/config.example.json

# Файл с ошибками: код завершения 1, корректные записи всё равно приняты
lab-analyzer import data/invalid_submissions.jsonl

# Подробный журнал в stderr
lab-analyzer import data/submissions.jsonl -v

# Запуск одного анализатора для сдачи, уже находящейся в памяти процесса (id сдачи, имя анализатора)
lab-analyzer analyze sub-001 length   # в отдельном процессе вернёт код 1: хранилище пусто

# Эквивалентный запуск без установленной команды
python -m lab_analyzer import data/submissions.jsonl
```

### Сравнение кода на сходство

```bash
# Потоковая загрузка корпуса и поиск top-k межстуденческих кандидатов
lab-analyzer compare data/corpus.jsonl sub-001 --top-k 5

# С конфигурацией сходства (n, шаблоны, порог review_threshold, evidence_limit) и фильтром задания
lab-analyzer compare data/corpus.jsonl sub-001 --top-k 5 --assignment-id assignment-01 --similarity-config data/similarity_config.json -v
```

### Оценка качества и замеры масштабируемости

```bash
# Замеры времени и памяти на синтетических корпусах (100, 1000, 5000 записей)
python scripts/benchmark_similarity.py --sizes 100 1000 5000

# Построение графиков по сохранённым отчётам в experiments/
python scripts/plot_similarity.py

# Профилирование запросов top-k через cProfile
python scripts/profile_similarity.py
```

| Код завершения | Значение |
| --- | --- |
| `0` | Всё успешно |
| `1` | Ошибки отдельных строк либо анализа / сравнения (корректные записи приняты) |
| `2` | Источник или конфигурация недоступны / некорректны |

> Хранилище и кеши живут в памяти процесса и между запусками не сохраняются. Команда `analyze <id> <имя>` работает только с уже загруженными в память данными; для импорта и анализа за один запуск используйте `import PATH --analyze`, а для поиска кандидатов по корпусу — `compare PATH SUBMISSION_ID`.


Пример ответа `import` (stdout — всегда один JSON-документ):

```json
{"accepted": ["sub-001", "sub-002"], "duplicate": ["sub-001"],
 "errors": [{"line_no": 2, "code": "invalid_json", "field": "json", "message": "..."}]}
```

### Использование как библиотеки

```python
from lab_analyzer.app import build_application
from lab_analyzer.config import load_similarity_config
from lab_analyzer.corpus_loader import stream_load_submissions
from lab_analyzer.sources import JSONLSource

sim_cfg = load_similarity_config("data/similarity_config.json")
app = build_application(similarity_config=sim_cfg)

stream_load_submissions(
    JSONLSource("data/corpus.jsonl"),
    app.submission_service,
    app.similarity_service,
)
top = app.similarity_service.top_k("sub-001", k=3)
for hit in top.hits:
    print(hit.right_id, hit.score, hit.evidence)
```

### Свой анализатор

Достаточно реализовать контракт и зарегистрировать фабрику — сервис менять не нужно:

```python
class MyAnalyzer:
    analyzer_id = "my"
    analyzer_version = "1.0"

    def analyze(self, submission, context):
        ...  # вернуть make_report(...)

registry.register("my", MyAnalyzer)
```

## Проверка качества

```bash
python -m pytest              # полный набор тестов
ruff check .                  # линтер
mypy src tests                # проверка типов
```
