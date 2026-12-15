# Lab Analyzer: Система приема и анализа лабораторных работ

Ядро информационной системы онлайн-школы для приёма, валидации, хранения версий и анализа лабораторных работ, включая baseline-сравнение кода на сходство по токеновым n-граммам и асинхронное выполнение задач с персистентным хранением в БД и HTTP API. Система реализует конвейер обработки сдач: от парсинга JSON и потокового чтения до сохранения неизменяемых доменных моделей, разрешения коллизий, поиска кандидатов, фонового запуска проверок и публикации результатов через HTTP. Код не исполняется, а рассматривается как текстовые данные.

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
| **Асинхронный исполнитель** | `JobExecutor` с лимитом параллелизма (`concurrency_limit`), ограниченной очередью и резервированием слотов (`Reservation`, `QueueFullError`, `ExecutorClosedError`), тайм-аутом, отменой ожидающих и выполняющихся задач, изоляцией ошибок и корректным завершением без неуправляемых задач (`on_interrupted`) |
| **Бэкенды выполнения** | `ThreadBackend` для потокового выполнения и `SubprocessBackend` для изоляции в дочернем процессе с жёстким завершением при тайм-ауте и отмене без оставления бесхозных процессов |
| **Персистентность и миграции** | Хранилище на SQLAlchemy async (`submissions`, `analysis_jobs`, `analysis_reports`) для SQLite и PostgreSQL, версионирование `config_hash`, идемпотентность по `idempotency_key` (`IdempotencyConflictError`), защита от второго активного задания (`JobInProgressError`), атомарное сохранение статуса `succeeded` вместе с отчётом (rollback при сбое), восстановление состояния после перезапуска и миграции Alembic с триггером неизменяемости сдач в PostgreSQL |
| **HTTP API и авторизация** | Сервис на FastAPI (`create_app`) с Bearer-аутентификацией и ролями `student` / `teacher` (проверка прав по владельцу и назначенным заданиям `assignments` с сокрытием чужих ресурсов через `404`), приём сдач (`201` / `200` / `409` / `403` / `400`), запуск анализа (`202`, идемпотентный повтор, `409` на конфликт ключа или активное задание, `429` при переполнении очереди), опрос статуса задания, отмена и получение отчётов |
| **Сборка и CLI** | Fail-fast валидация конфигурации при сборке, адаптер `accept_payload` (DTO → домен → приём), команды CLI (`import` с флагом `--analyze`, `analyze`, `compare`, `serve`) с выдачей JSON в `stdout`, журналов в `stderr` (`-v`) и кодами завершения `0`, `1` и `2` |

## Архитектура

```mermaid
---
config:
  flowchart:
    nodeSpacing: 35
    rankSpacing: 45
---
flowchart TB
    subgraph IO["Вход, CLI и HTTP API"]
        SRC["Источники<br/>JSONL · InMemory · Stream"]
        CLI["CLI<br/>import · analyze · compare · serve"]
        API["HTTP API (FastAPI)<br/>auth · submissions · jobs · reports"]
        APP["Сборка и конфиг<br/>build_application() · Settings"]
    end

    subgraph Core["Ядро сдач и заданий"]
        IMP["Загрузка<br/>importer · corpus_loader"]
        SVC["SubmissionService / JobService<br/>парсинг · хеш · идемпотентность"]
        EXEC["JobExecutor и бэкенды<br/>ThreadBackend · SubprocessBackend"]
        REPO[("Хранилище (SQLite / Postgres)<br/>submissions · jobs · reports · Alembic")]
    end

    subgraph Analysis["Анализ и сходство"]
        ASVC["AnalysisService<br/>реестр · плагины · отчёты"]
        SSVC["Сервис сходства<br/>full / index / pruned · кеш"]
        IDX["Индекс и признаки<br/>InvertedIndex · n-граммы"]
        EVAL["Оценка качества<br/>tune / eval · метрики"]
    end

    CLI --> APP
    API --> APP
    CLI --> IMP
    CLI --> ASVC
    CLI --> SSVC
    SRC --> IMP
    IMP --> SVC --> REPO
    APP -.-> SVC & ASVC & SSVC
    API --> SVC
    SVC --> EXEC
    EXEC --> ASVC
    EXEC --> REPO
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
python -m pip install -e '.[dev,api]'          # плюс '.[plots]' для графиков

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

| Код завершения | Значение |
| --- | --- |
| `0` | Всё успешно |
| `1` | Ошибки отдельных строк либо анализа / сравнения (корректные записи приняты) |
| `2` | Источник или конфигурация недоступны / некорректны |

> Потоковый конвейер сравнения работает в памяти процесса, тогда как сервис заданий и HTTP API сохраняют сдачи, задания и отчёты в БД (SQLite или PostgreSQL) и восстанавливают состояние после перезапуска.
> 

Пример ответа `import` (stdout — всегда один JSON-документ):

```json
{"accepted": ["sub-001", "sub-002"], "duplicate": ["sub-001"],
 "errors": [{"line_no": 2, "code": "invalid_json", "field": "json", "message": "..."}]}

```

### Использование как библиотеки

```python
from lab_analyzer.app import build_application

app = build_application()                       # конфигурация проверяется сразу
app.submission_service.accept(raw_submission)   # dict из JSON
for report in app.analyze_all("sub-001"):
    print(report.analyzer_id, report.findings[0].explanation)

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

## Анализ сходства

Корпус учебный и синтетический: он собирается детерминированно (`lab-analyzer-sim build-corpus`, seed 42), метки задаются по происхождению примера, а не по `score`. `derivation_relation` и `template_only` — происхождение примера, а не вердикт о плагиате. Метрики не описывают реальных студентов.

### Команды

```bash
# Top-k похожих работ для одной сдачи (полный перебор или индекс)
lab-analyzer-sim topk --corpus data/similarity/corpus.jsonl --config data/similarity/config.json --id lr2-045 -k 3
lab-analyzer-sim topk --corpus data/similarity/corpus.jsonl --config data/similarity/config.json --id lr2-045 --method inverted-index --max-df 0.2

# Все допустимые пары задания в JSONL (stdout — один JSON-итог)
lab-analyzer-sim compare --corpus data/similarity/corpus.jsonl --config data/similarity/config.json --output pairs.jsonl --min-score 0.3

# Порог на tune, метрики на eval, ошибки, эффект шаблона, индекс
lab-analyzer-sim evaluate --data-dir data/similarity --config data/similarity/config.json \
    --template-v2 data/similarity/config_template_v2.json --output results/similarity/experiment.json

# Время и память на синтетических записях (медиана из 3, seed 42)
lab-analyzer-sim benchmark --sizes 100 1000 5000 --repeats 3 --seed 42 --output results/similarity/benchmark.json
python scripts/plot_similarity.py                      # графики в docs/images

# Корпус
lab-analyzer-sim build-corpus --output-dir data/similarity
lab-analyzer-sim verify-corpus --data-dir data/similarity

```

Коды завершения те же: `0` — успех, `1` — ошибки отдельных записей или операции (неизвестная сдача, ошибки строк корпуса), `2` — источник или конфигурация недоступны или некорректны.


### Использование как библиотеки

```python
from pathlib import Path
from lab_analyzer.similarity import SimilarityService, load_similarity_config
from lab_analyzer.sources import JSONLSource

config = load_similarity_config(Path("data/similarity/config.json"))
service, summary = SimilarityService.build(config, JSONLSource(Path("data/similarity/corpus.jsonl")))

top = service.top_k("lr2-045", k=3)                       # полный перебор
fast = service.top_k("lr2-045", k=3, method="inverted-index", max-df=0.2)
pair = service.compare("lr2-022", "lr2-045")              # PairResult: score, evidence, шаблон
print(pair.to_dict()["explanation"])

```

Подключение к реестру анализаторов одной регистрацией, без правки центрального сервиса:

```python
from lab_analyzer.similarity.analyzer import build_similarity_application

app = build_similarity_application(service)               # анализатор "similarity" рядом с базовыми

```

### Сценарий: обновление шаблона задания

```python
from dataclasses import replace
from lab_analyzer.similarity import TemplateRule

new_rule = TemplateRule("assignment-01", "2", "from typing import Iterable\n\ndef solve(values: Iterable[int]) -> int:\n")
config_v2 = replace(config.with_template(new_rule), config_version="2")

SimilarityService(config_v2, service.store)               # StaleIndexError: признаки построены для шаблона v1
service_v2, _ = SimilarityService.build(config_v2, JSONLSource(Path("data/similarity/corpus.jsonl")))

```

Меняются `config_hash`, `scoring_hash`, `template_version` в отчёте и версия индекса; старые записи кеша не используются, потому что их ключи содержат шаблон. Оценки пар с шаблоном падают после обновления правила.

## Выполнение задач, БД и HTTP API

Рабочая БД — PostgreSQL (`docker-compose.yml` поднимает локальный экземпляр; пароль задаётся переменной окружения, в репозитории его нет). SQLite допустим для тестов и быстрого запуска.

### База данных и миграции

```bash
export POSTGRES_PASSWORD=...                 # только для docker compose
docker compose up -d
export DATABASE_URL='postgresql+asyncpg://lab:<пароль>@localhost/lab'
alembic upgrade head                         # схема: submissions, analysis_jobs, analysis_reports
alembic downgrade base                       # откат

```

### Запуск HTTP API

Токены берутся из локального файла (образец — `data/auth_tokens.example.json`, значения нужно заменить; файл с настоящими токенами в репозиторий не добавляется).

```bash
export DATABASE_URL=... LAB_AUTH_CONFIG=/путь/к/tokens.json
export LAB_CONCURRENCY=3 LAB_QUEUE_LIMIT=100 LAB_JOB_TIMEOUT=30 LAB_BACKEND=thread   # или subprocess
python -m lab_analyzer.api                   # [http://127.0.0.1:8000](http://127.0.0.1:8000), документация: /docs

```

| Переменная | Значение по умолчанию | Смысл |
| --- | --- | --- |
| `DATABASE_URL` | — | `postgresql+asyncpg://...` или `sqlite+aiosqlite:///файл` |
| `LAB_AUTH_CONFIG` | — | JSON с токенами, ролями и заданиями преподавателей |
| `LAB_CONFIG` | конфигурация по умолчанию | JSON задания и контекста |
| `LAB_CONCURRENCY` | `3` | одновременно работающих анализаторов |
| `LAB_QUEUE_LIMIT` | `100` | ожидающих заданий |
| `LAB_JOB_TIMEOUT` | `30` | секунд на задание |
| `LAB_BACKEND` | `thread` | `thread` или `subprocess` |

Пример (токены условные):

```bash
curl -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d @submission.json localhost:8000/submissions                      # 201 / 200 / 409
curl -H "Authorization: Bearer $TOKEN" -H 'Idempotency-Key: run-001' \
     -H 'Content-Type: application/json' -d '{"analyzer_id": "length"}' \
     localhost:8000/submissions/sub-001/analysis                         # 202, job_id в ответе
curl -H "Authorization: Bearer $TOKEN" localhost:8000/jobs/<job_id>      # статус
curl -H "Authorization: Bearer $TOKEN" localhost:8000/submissions/sub-001/reports
curl -X POST -H "Authorization: Bearer $TOKEN" localhost:8000/jobs/<job_id>/cancel

```

| Код | Когда |
| --- | --- |
| `202` | задание принято (в том числе повтор того же `Idempotency-Key`) |
| `400` / `409` | ошибка данных сдачи / конфликт версии сдачи, другая нагрузка под тем же ключом, уже есть активное задание, отмена завершённого |
| `401` | нет или неверный токен |
| `403` | попытка создать сдачу с чужим `student_id` или от имени преподавателя |
| `404` | объект не существует либо недоступен: различить нельзя |
| `422` | неверный запрос, неизвестный анализатор |
| `429` | очередь заполнена (`Retry-After: 1`), запись о задании не создаётся |

### Состояния и политики

* `pending` — запись есть, анализ не начат; `running` — выполняется; `succeeded` — отчёт сохранён; `failed` — ошибка анализатора или прерывание рестартом (`error.code = interrupted`); `timed_out`; `cancelled`.
* Ошибка одного задания не останавливает остальные (collect-errors).
* Повтор после `failed` — новый ключ и новая попытка (`attempt_no`), история сохраняется.
* Очередь в памяти процесса — кеш базы. После перезапуска ожидающие задания подгружаются из БД, а выполнявшиеся помечаются `failed/interrupted`.
* Поток нельзя прервать: после тайм-аута или отмены он дорабатывает в фоне (размер пула равен `concurrency_limit`). Для жёсткой отмены используйте `LAB_BACKEND=subprocess`.
* Работает один процесс сервиса; несколько экземпляров над одной БД не поддерживаются.



### Замеры и графики

```bash
python scripts/benchmark_jobs.py --db sqlite+aiosqlite:///bench.db --db "$DATABASE_URL"
python scripts/plot_jobs.py                  # графики пропускной способности и задержек

```

### Тесты сервиса заданий и API

```bash
python -m pytest tests/test_executor.py tests/test_job_service.py tests/test_migrations.py tests/test_api.py tests/test_subprocess.py
TEST_DATABASE_URL="postgresql+asyncpg://lab:devpass@localhost:5432/lab" python -m pytest   # + PostgreSQL

```

Тесты, зависящие от PostgreSQL, пропускаются, если `TEST_DATABASE_URL` не задан.

## Проверка качества

```bash
python -m pytest              # полный набор тестов (часть требует TEST_DATABASE_URL)
ruff check src tests          # линтер
mypy src tests                # проверка типов

```
