<div align="center">

**МИНИСТЕРСТВО НАУКИ И ВЫСШЕГО ОБРАЗОВАНИЯ РОССИЙСКОЙ ФЕДЕРАЦИИ**

**ФЕДЕРАЛЬНОЕ ГОСУДАРСТВЕННОЕ АВТОНОМНОЕ ОБРАЗОВАТЕЛЬНОЕ УЧРЕЖДЕНИЕ ВЫСШЕГО ОБРАЗОВАНИЯ**

**«МОСКОВСКИЙ АВИАЦИОННЫЙ ИНСТИТУТ**

(национальный исследовательский университет)»

Институт №8 «Компьютерные науки»

---

**Отчёт по лабораторной работе № 3**

## «Конкурентная обработка и состояние системы»

&nbsp;

| | |
|---|---|
| **Название проекта** | Lab Analyzer — система приёма и анализа лабораторных работ |
| **Предмет** | Библиотеки и фреймворки Python |
| **Студент** | Немкова Анастасия Романовна |
| **Группа** | М8О-103СВ-26 |
| **Траектория** | Backend |
| **Уровень** | Углублённый |

г. Москва, 2026

</div>

---

## Содержание

1. [Цель](#цель)
2. [Ход работы](#ход-работы)
3. [Выполненные требования](#выполненные-требования)
4. [Команды проверки](#команды-проверки)
5. [Измерения](#измерения)
6. [Известные ограничения](#известные-ограничения)

---

## Цель

Цель работы — превратить анализатор в управляемый исполнитель задач с сохранением состояния в базе данных и доступом по HTTP. В работе задействованы асинхронный цикл событий (`asyncio`), потоки и процессы, транзакции в базе данных, ограничения целостности и интеграционные тесты на SQLite и PostgreSQL.

Границы работы: исходный код сдач по-прежнему не исполняется, а обрабатывается как текст; синхронный запуск анализаторов не переписывался на `async`; аутентификация учебная и строится на фиксированных токенах из файла конфигурации, а сам сервис рассчитан на работу в одном процессе.

---

## Ход работы

Работа выполнялась в два этапа.

### Этап А: Ограниченный исполнитель

На первом этапе реализованы модель задания, управление очередью, отмена и тайм-ауты, изоляция ошибок и запуск анализаторов вне цикла событий:

* **Модель задания и переходы статусов.** Описана неизменяемая запись `AnalysisJob` и задана таблица допустимых переходов между статусами `pending`, `running`, `succeeded`, `failed`, `timed_out` и `cancelled`, где завершающие статусы больше никуда не переходят.
* **Разделение постановки и выполнения.** Постановка задачи разделена на предварительное бронирование места (`reserve()`), фиксацию в очереди (`commit(job)`) и освобождение слота (`release()`), а само выполнение ведут рабочие корутины с ограничением `concurrency_limit`.
* **Ограниченная очередь.** Ёмкость очереди (`queue_limit`) учитывает как задачи в очереди, так и активные резервы; при нехватке мест выбрасывается исключение `QueueFullError`, запись о задании не создаётся, а принятая сдача остаётся в базе.
* **Тайм-аут и отмена.** Ограничение длительности задаётся через `asyncio.timeout`; задачу до старта можно снять из очереди с возвратом слота (`cancel_pending`), а запущенную — отменить (`cancel_running`) с пробросом `CancelledError` наверх, при этом итоговый статус фиксирует рабочий.
* **Политика ошибок.** Ошибка одного задания записывается в его статус `failed` (с кодом `analysis_failed` или `internal_error` без раскрытия деталей исключения) и не останавливает ни другие задания, ни самих рабочих.
* **Остановка исполнителя.** Метод `stop()` прекращает приём новых задач, переводит выполняющиеся задачи в прерванное состояние (`interrupted`), оставляет ожидающие задачи в статусе `pending` и дожидается завершения рабочих корутин так, чтобы неуправляемых задач не оставалось.
* **Вынос синхронного анализа из цикла событий.** Запуск анализаторов вынесен в два бэкенда (`AnalysisBackend`): пул потоков (`ThreadBackend`) и отдельный дочерний процесс на задачу (`SubprocessBackend`), который при отмене или тайм-ауте принудительно завершается.
* **Управляемый адаптер для тестов.** Для детерминированных проверок без случайных пауз реализован `ControlledAnalyzer` с режимами `ok`, `delay`, `error` и `hang` и счётчиками текущей и пиковой параллельности.

### Этап Б: Хранение и интерфейс

На втором этапе добавлены персистентное хранение в базе данных, миграции схемы, защита от гонок при постановке и HTTP-интерфейс:

* **Хранилище и миграции.** Через SQLAlchemy async и Alembic созданы таблицы `submissions`, `analysis_jobs` и `analysis_reports` для PostgreSQL (`asyncpg`) и SQLite (`aiosqlite`); каждая операция открывает свою сессию (`AsyncSession`), а в PostgreSQL миграция добавляет триггер, запрещающий изменение (`UPDATE`) уже принятых сдач.
* **Атомарность результата.** Переход задания в `succeeded` и запись отчёта идут в одной транзакции с условным обновлением по статусу `running`: если отчёт не записался, транзакция откатывается и статус `succeeded` без отчёта не появляется.
* **Поведение при перезапуске.** При старте сервис переводит зависшие задачи со статусом `running` в `failed` (`interrupted`), а задачи в статусе `pending` догружает в очередь по мере освобождения мест; история заданий и отчёты читаются из базы.
* **Идемпотентность.** По заголовку `Idempotency-Key` в рамках пользователя проверяются параметры задачи: повтор с теми же данными возвращает уже существующее задание, при других параметрах возвращается конфликт (`409` / `IdempotencyConflictError`), а повторный запуск после сбоя создаёт новую попытку (`attempt_no`).
* **HTTP API и роли.** На FastAPI подняты ручки `POST /submissions`, `POST /submissions/{id}/analysis` (`202`), `GET /jobs/{id}`, `GET /submissions/{id}/reports` и `POST /jobs/{id}/cancel`; проверяются Bearer-токены и роли `student` и `teacher` (с учётом назначенных заданий `assignments`), а недоступные или несуществующие объекты отдают `404`.

### Основной вариант Backend

Сервисный слой `JobService` скрывает работу с базой данных и `JobExecutor` за единым программным интерфейсом: постановку сдач и задач, опрос статуса, отмену, получение отчётов и восстановление состояния после перезапуска. Сетевые вызовы и запросы к базе выполняются асинхронно в цикле событий, а синхронный анализ работает в потоке или отдельном процессе.

### Углублённый уровень: конкурентная постановка

Защита при одновременных запросах строится на ограничениях и индексах базы данных.

| Ограничение | Что исключает |
|---|---|
| `UNIQUE (requested_by, idempotency_key)` | два задания по одному ключу при параллельных запросах |
| `UNIQUE (submission_id, analyzer_id, config_hash, attempt_no)` | повтор номера попытки |
| уникальный частичный индекс `uq_job_active` по `(submission_id, analyzer_id, config_hash) WHERE status IN ('pending','running')` | два активных задания для одной сдачи, анализатора и конфигурации |
| `CHECK (status IN (...))` | недопустимые статусы |

При нарушении ограничения транзакция откатывается, зарезервированный слот в очереди освобождается, после чего сервис либо возвращает задание, созданное параллельным запросом с тем же ключом, либо отдаёт конфликт (`409` / `JobInProgressError`).

### Состояния задания и границы транзакций

| Переход | Кто инициирует | Транзакция | Запись |
|---|---|---|---|
| — → `pending` | `POST .../analysis` | постановка: проверка ключа, номер попытки, `INSERT` | `created_at` |
| `pending` → `running` | рабочий | отдельная | `started_at` |
| `running` → `succeeded` | рабочий | **одна** с вставкой отчёта | `finished_at`, отчёт |
| `running` → `failed` | ошибка адаптера, сбой сохранения, прерывание остановкой или рестартом | отдельная | код и сообщение |
| `running` → `timed_out` | `asyncio.timeout` | отдельная | `timeout` |
| `pending`/`running` → `cancelled` | `POST /jobs/{id}/cancel` | отдельная | `finished_at` |

Каждый переход — условный `UPDATE ... WHERE status IN (допустимые источники)`: выигрывает тот, кто первым зафиксировал переход, проигравший получает `False` и ничего не меняет.

---

## Выполненные требования

### Обязательный результат

| № | Требование задания | Как выполнено | Где проверено тестами |
|:-:|---|---|---|
| 1 | Модель задания с идентификаторами, статусом, попыткой и метками времени | Реализована неизменяемая модель `AnalysisJob`, статусы `JobStatus` и таблица переходов `ALLOWED_TRANSITIONS` с запретом переходов из терминальных состояний | `test_job_models.py`: `test_job_fields_and_status_sets`, `test_valid_transitions_and_timestamps`, `test_forbidden_transitions_raise`, `test_failed_transition_records_error_metadata`, `test_job_carries_requester_and_idempotency_key` |
| 2 | Разделение бронирования места, постановки и выполнения | В `JobExecutor` выделены методы `reserve()`, `commit()` и `release()`, а запуск задач выполняют рабочие корутины | `test_executor.py`: `test_reservation_commit_and_release`, `test_twenty_jobs_respect_concurrency_limit_three` |
| 3 | Управляемый медленный адаптер для тестов | Сделан адаптер `ControlledAnalyzer` с режимами `ok`, `delay`, `error` и `hang` и событиями для синхронизации в тестах | `test_job_service.py`, `test_api.py` |
| 4 | Ограничения на параллелизм и очередь | В `JobExecutor` и `JobService` заданы лимиты одновременных задач (`concurrency_limit`) и ожидающих задач (`queue_limit`) | `test_executor.py`: `test_twenty_jobs_respect_concurrency_limit_three`, `test_queue_overflow_is_explicit_and_bounded`, `test_invalid_executor_parameters` |
| 5 | Явный отказ при переполнении очереди без потери сдачи | При заполненной очереди выбрасывается `QueueFullError` (в API возвращается `429` с заголовком `Retry-After`), а сдача остаётся в БД | `test_executor.py`: `test_queue_overflow_is_explicit_and_bounded`; `test_job_service.py`: `test_queue_overflow_rejects_and_keeps_submission`; `test_api.py`: `test_queue_full_returns_429` |
| 6 | Тайм-аут и отмена задачи до старта и во время выполнения | Добавлены `asyncio.timeout`, снятие ожидающей задачи (`cancel_pending`), отмена выполняющейся (`cancel_running`) и ручка `POST /jobs/{id}/cancel` | `test_executor.py`: `test_cancel_pending_job_before_start_frees_slot`, `test_cancel_running_job_propagates_cancelled_error_and_keeps_worker`, `test_cancel_while_starting_is_honoured`, `test_timeout_marks_job_timed_out_and_continues`; `test_job_service.py`: `test_cancel_pending_and_running`, `test_cancel_of_finished_job_changes_nothing`, `test_timeout_sets_timed_out`; `test_api.py`: `test_cancel_running_job_over_http`, `test_cancel_finished_job_conflicts` |
| 7 | Проброс `CancelledError` без проглатывания | Исключение `CancelledError` при отмене задачи или рабочего не глушится, а пробрасывается дальше после фиксации статуса | `test_executor.py`: `test_cancel_running_job_propagates_cancelled_error_and_keeps_worker`, `test_worker_cancellation_propagates`; `test_subprocess.py`: `test_subprocess_cancellation_propagates_and_kills_child` |
| 8 | Выполнение анализа вне цикла событий | Синхронный анализ запускается через `ThreadBackend` или `SubprocessBackend` с завершением дочернего процесса при отмене и тайм-ауте | `test_subprocess.py`: `test_subprocess_matches_thread_backend`, `test_subprocess_adapter_error_raises_analysis_failure`, `test_subprocess_timeout_terminates_child`, `test_subprocess_cancellation_propagates_and_kills_child`, `test_service_timeout_with_subprocess_backend` |
| 9 | Отсутствие неуправляемых задач после остановки | Метод `stop()` закрывает приём новых задач, прерывает активные (`interrupted`), не запускает ожидающие и ждёт завершения рабочих | `test_executor.py`: `test_stop_leaves_no_unmanaged_tasks`, `test_on_idle_triggered_after_completion`; `test_job_service.py`: `test_stop_marks_running_as_interrupted_and_pending_stay_pending` |
| 10 | Изоляция ошибок заданий (`collect-errors`) | Сбой одного задания переводит в `failed` только его и не мешает остальным заданиям и рабочим | `test_executor.py`: `test_collect_errors_isolates_failure_and_preserves_other_results`, `test_on_started_false_skips_handler`; `test_job_service.py`: `test_adapter_error_isolated_and_retry_creates_new_attempt`; `test_api.py`: `test_failed_job_reports_error_and_second_active_job_conflicts` |
| 11 | Сохранение сдач, заданий и отчётов | Реализованы таблицы SQLAlchemy async, миграции Alembic и запрет изменения сдач (в коде и триггером в PostgreSQL) | `test_job_service.py`: `test_submission_accepted_duplicate_conflict_and_immutable`, `test_job_succeeds_and_report_is_stored`; `test_migrations.py`: `test_migration_matches_models`, `test_constraints_exist_after_migration`, `test_submission_update_is_forbidden_in_postgres` |
| 12 | Атомарность статуса `succeeded` и отчёта | Переход в `succeeded` и вставка отчёта выполняются в одной транзакции; при ошибке записи отчёта транзакция откатывается | `test_job_service.py`: `test_rollback_leaves_no_succeeded_status_without_report` |
| 13 | Чтение истории после перезапуска и обработка незавершённых задач | При старте `JobService.start()` незавершённые `running` помечаются `interrupted`, а `pending` догружаются в очередь; история читается из БД | `test_job_service.py`: `test_history_is_readable_after_restart_and_unfinished_are_resolved`, `test_pending_jobs_beyond_queue_limit_are_fed_from_database`; `test_api.py`: `test_state_is_readable_after_restart` |
| 14 | Идемпотентность, конфликт нагрузки и новая попытка | Повтор с тем же ключом и параметрами возвращает то же задание, при других параметрах даёт конфликт (`409`), а после сбоя создаётся новая попытка (`attempt_no`) | `test_job_service.py`: `test_idempotent_replay_returns_same_job_and_runs_once`, `test_same_key_with_other_payload_conflicts`, `test_second_key_while_active_is_rejected`, `test_adapter_error_isolated_and_retry_creates_new_attempt`; `test_api.py`: `test_analysis_is_accepted_with_202_and_idempotent` |
| 15 | HTTP API на FastAPI и пять маршрутов | Реализованы `POST /submissions`, `POST /submissions/{id}/analysis`, `GET /jobs/{id}`, `GET /submissions/{id}/reports` и `POST /jobs/{id}/cancel` | `test_api.py` |
| 16 | Статусы ответов и скрытие недоступных объектов | Возвращаются коды `202`, `409`, `429` и `404`, причём недоступный или несуществующий объект отдаёт `404` | `test_api.py`: `test_request_validation`, `test_queue_full_returns_429`, `test_job_and_report_access_rules`, `test_cancel_finished_job_conflicts` |
| 17 | Тестовая аутентификация и роли `student` и `teacher` | Добавлена проверка Bearer-токенов, ролей `student` и `teacher` и назначенных заданий `assignments` у преподавателя | `test_api.py`: `test_authentication_required`, `test_create_submission_statuses_and_ownership`, `test_job_and_report_access_rules`, `test_token_config_validation`, `test_settings_from_env` |
| 18 | Разделение сессий БД между задачами | Каждая операция открывает отдельную асинхронную сессию через фабрику сессий без общего шаринга между задачами | `test_job_service.py`, `test_api.py` |
| 19 | Измерения времени, пропускной способности и ошибок | Добавлен скрипт замеров `scripts/benchmark_jobs.py` для разных бэкендов, лимитов и СУБД | Замеры на SQLite и PostgreSQL |

### Обязательные проверки

| Сценарий | Тест-функция |
|---|---|
| 20 заданий при лимите параллелизма 3 | `test_twenty_jobs_respect_concurrency_limit_three` (`test_executor.py`), `test_twenty_jobs_with_limit_three_and_all_results_saved` (`test_job_service.py`) |
| Переполнение очереди и сохранение сдачи | `test_queue_overflow_is_explicit_and_bounded` (`test_executor.py`), `test_queue_overflow_rejects_and_keeps_submission` (`test_job_service.py`), `test_queue_full_returns_429` (`test_api.py`) |
| Отмена ожидающего и выполняющегося задания | `test_cancel_pending_job_before_start_frees_slot`, `test_cancel_running_job_propagates_cancelled_error_and_keeps_worker`, `test_cancel_while_starting_is_honoured` (`test_executor.py`), `test_cancel_pending_and_running` (`test_job_service.py`), `test_cancel_running_job_over_http` (`test_api.py`) |
| Тайм-аут выполнения задания | `test_timeout_marks_job_timed_out_and_continues` (`test_executor.py`), `test_timeout_sets_timed_out` (`test_job_service.py`), `test_service_timeout_with_subprocess_backend` (`test_subprocess.py`) |
| Изоляция ошибки адаптера и повтор с новой попыткой | `test_collect_errors_isolates_failure_and_preserves_other_results` (`test_executor.py`), `test_adapter_error_isolated_and_retry_creates_new_attempt` (`test_job_service.py`) |
| Повтор ключа идемпотентности и конфликт нагрузки | `test_idempotent_replay_returns_same_job_and_runs_once`, `test_same_key_with_other_payload_conflicts` (`test_job_service.py`), `test_analysis_is_accepted_with_202_and_idempotent` (`test_api.py`) |
| Откат при сбое записи отчёта | `test_rollback_leaves_no_succeeded_status_without_report` (`test_job_service.py`) |
| Чтение состояния и истории после перезапуска | `test_history_is_readable_after_restart_and_unfinished_are_resolved`, `test_pending_jobs_beyond_queue_limit_are_fed_from_database` (`test_job_service.py`), `test_state_is_readable_after_restart` (`test_api.py`) |
| Конкурентная постановка с одним ключом и с разными ключами | `test_parallel_requests_with_one_key_create_one_job`, `test_parallel_requests_with_different_keys_allow_one_active` (`test_job_service.py`) |
| Права доступа (`student`, `teacher`, чужие ресурсы) | `test_create_submission_statuses_and_ownership`, `test_job_and_report_access_rules`, `test_token_config_validation` (`test_api.py`) |

### Тесты

| Файл | Что проверяет |
|---|---|
| `test_job_models.py` | Поля `AnalysisJob`, множества активных и завершающих статусов, разрешённые и запрещённые переходы, метки времени и метаданные ошибок  |
| `test_executor.py` | Параллелизм и очередь `JobExecutor`, резервирование и возврат слотов, отмену до старта и во время старта, проброс `CancelledError`, тайм-аут, изоляцию ошибок и остановку без висящих задач  |
| `test_job_service.py` | Приём сдач и неизменяемость, идемпотентность и конфликты, переполнение очереди, отмену, тайм-аут, повторные попытки, гонки при параллельных запросах, откат без отчёта и восстановление после рестарта на SQLite и PostgreSQL  |
| `test_api.py` | Аутентификацию, права ролей `student` и `teacher`, коды ответов HTTP, отмену по API, чтение после перезапуска и разбор переменных окружения/токенов |
| `test_migrations.py` | Совпадение схемы после миграций Alembic с моделями SQLAlchemy, срабатывание ограничений в БД и запрет `UPDATE` для сдач в PostgreSQL  |
| `test_subprocess.py` | Совпадение результатов `SubprocessBackend` и `ThreadBackend`, обработку ошибок анализатора, завершение дочернего процесса при отмене и тайм-ауте и отсутствие процессов-зомби |

---

## Команды проверки

**Установка**

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\Activate.ps1
python -m pip install -e '.[dev,api]'

```

**Миграция БД**

```bash
export POSTGRES_PASSWORD=devpass
docker compose up -d
export DATABASE_URL="postgresql+asyncpg://lab:devpass@localhost:5432/lab"
alembic upgrade head
alembic current

```

**Автотесты**

```bash
python -m pytest tests/test_job_models.py tests/test_executor.py tests/test_job_service.py tests/test_api.py tests/test_migrations.py tests/test_subprocess.py
TEST_DATABASE_URL="postgresql+asyncpg://lab:devpass@localhost:5432/lab" python -m pytest tests/test_job_service.py tests/test_api.py tests/test_migrations.py
python -m pytest

```

*(Если `TEST_DATABASE_URL` не задан, ветка тестов на PostgreSQL пропускается, а проверка триггера PostgreSQL пропускается на SQLite.)*

**Статические проверки**

```bash
ruff check .
mypy src tests

```

**Запуск сервиса**

```bash
export DATABASE_URL="postgresql+asyncpg://lab:devpass@localhost:5432/lab"
export LAB_AUTH_CONFIG=/tmp/tokens.json
export LAB_CONCURRENCY=2
export LAB_QUEUE_LIMIT=10
export LAB_JOB_TIMEOUT=30.0
export LAB_BACKEND=thread

python -m lab_analyzer.api

```

*(Сервис поднимается на `http://127.0.0.1:8000`; в файле `/tmp/tokens.json` задаются токены, роли `student` / `teacher` и список `assignments` для преподавателя.)*

**Примеры HTTP-запросов**

```bash
# 1. Приём сдачи от студента
curl -i -X POST [http://127.0.0.1:8000/submissions](http://127.0.0.1:8000/submissions) \
  -H "Authorization: Bearer student-alice-token" \
  -H "Content-Type: application/json" \
  -d '{
    "schema_version": 1,
    "submission_id": "sub-001",
    "student_id": "student-001",
    "assignment_id": "assignment-01",
    "submitted_at": "2026-12-15T12:00:00+00:00",
    "code": "def add(a: int, b: int) -> int:\n    return a + b\n"
  }'

# 2. Постановка задания на анализ в очередь (возвращает 202 и job_id)
curl -i -X POST [http://127.0.0.1:8000/submissions/sub-001/analysis](http://127.0.0.1:8000/submissions/sub-001/analysis) \
  -H "Authorization: Bearer student-alice-token" \
  -H "Idempotency-Key: idem-sub-001-length-1" \
  -H "Content-Type: application/json" \
  -d '{"analyzer_id": "length"}'

# 3. Проверка статуса задания
curl -s [http://127.0.0.1:8000/jobs/](http://127.0.0.1:8000/jobs/)<job_id> \
  -H "Authorization: Bearer student-alice-token" | python -m json.tool

# 4. Получение отчётов по сдаче (от имени преподавателя с доступом к assignment-01)
curl -s [http://127.0.0.1:8000/submissions/sub-001/reports](http://127.0.0.1:8000/submissions/sub-001/reports) \
  -H "Authorization: Bearer teacher-ivan-token" | python -m json.tool

# 5. Отмена задания
curl -i -X POST [http://127.0.0.1:8000/jobs/](http://127.0.0.1:8000/jobs/)<job_id>/cancel \
  -H "Authorization: Bearer student-alice-token"

```

**Замеры**

```bash
export DATABASE_URL="postgresql+asyncpg://lab:devpass@localhost:5432/lab"
python scripts/benchmark_jobs.py --db sqlite+aiosqlite:///bench.db --db "$DATABASE_URL"

```

---

## Измерения

### Модель нагрузки и среда

Набор из 60 заданий, один и тот же для всех режимов; каждое десятое задание использует анализатор `boom` и завершается ошибкой (6 ошибок). Нагрузки:

- `io` — блокирующая пауза 50 мс на задание (модель вызова внешнего сервиса);
- `cpu` — цикл на чистом Python, около 40 мс процессорного времени на задание.

Время считается от постановки первого задания до терминального статуса последнего (постановка, БД, анализ, запись отчёта). 3 повтора, медиана. 

Среда: Python 3.12.3, Linux, **1 виртуальное ядро**, PostgreSQL 16 на том же хосте. Строка `direct` — те же анализы подряд без БД и исполнителя.

### Нагрузка ввода-вывода (`io`)

| БД | Режим | Время, с | Пропускная способность, задан/с | Ошибок |
| --- | --- | --- | --- | --- |
| `sqlite` | `direct` | 2.73 | 22.0 | — |
| `sqlite` | `sequential` | 3.57 | 16.8 | 6 |
| `sqlite` | `threads-4` | 1.11 | 54.0 | 6 |
| `sqlite` | `threads-8` | 0.90 | 67.0 | 6 |
| `sqlite` | `processes-4` | 3.72 | 16.1 | 6 |
| `postgresql` | `direct` | 2.73 | 22.0 | — |
| `postgresql` | `sequential` | 3.89 | 15.4 | 6 |
| `postgresql` | `threads-4` | 1.06 | 56.7 | 6 |
| `postgresql` | `threads-8` | 0.82 | 73.4 | 6 |
| `postgresql` | `processes-4` | 4.25 | 14.1 | 6 |

![Нагрузка ввода-вывода](images/throughput_io.png)

### Вычислительная нагрузка (`cpu`)

| БД | Режим | Время, с | Пропускная способность, задан/с | Ошибок |
| --- | --- | --- | --- | --- |
| `sqlite` | `direct` | 1.93 | 31.0 | — |
| `sqlite` | `sequential` | 2.83 | 21.2 | 6 |
| `sqlite` | `threads-4` | 2.82 | 21.3 | 6 |
| `sqlite` | `threads-8` | 2.90 | 20.7 | 6 |
| `sqlite` | `processes-4` | 4.04 | 14.8 | 6 |
| `postgresql` | `direct` | 2.13 | 28.1 | — |
| `postgresql` | `sequential` | 3.32 | 18.1 | 6 |
| `postgresql` | `threads-4` | 2.76 | 21.7 | 6 |
| `postgresql` | `threads-8` | 2.76 | 21.7 | 6 |
| `postgresql` | `processes-4` | 4.04 | 14.9 | 6 |

![Вычислительная нагрузка](images/throughput_cpu.png)

* **Нагрузка ввода-вывода (`io`).** Потоки дают заметный прирост скорости за счёт перекрытия ожиданий: на `sqlite` время падает с `3.57 с` в `sequential` до `1.11 с` (`threads-4`) и `0.90 с` (`threads-8`), а на `postgresql` — с `3.89 с` до `1.06 с` (`threads-4`) и `0.82 с` (`threads-8`, до `73.4 задан/с`).
* **Вычислительная нагрузка (`cpu`).** Потоки (`threads-4` и `threads-8`) работают примерно на уровне `sequential` (`2.82–2.90 с` на `sqlite` и `2.76 с` на `postgresql`), потому что код на чистом Python упирается в GIL.
* **Режим `processes-4`.** На таких задачах он медленнее `sequential` (`3.72 с` и `4.04 с` на `sqlite`; `4.25 с` и `4.04 с` на `postgresql`) из-за стоимости запуска отдельных процессов, но нужен там, где критична изоляция и принудительное завершение зависшего или отменяемого анализа.
* **Накладные расходы сервиса.** Разница между `direct` и `sequential` отражает стоимость работы с БД, статусами заданий и записью отчётов; во всех режимах с ошибками зафиксировано ровно 6 ошибок.

---


## Известные ограничения

1. **Один процесс сервиса.** Очередь в памяти работает как кеш поверх БД; запуск нескольких экземпляров сервиса над одной базой данных не поддерживается.
2. **Непрерываемость потока.** После отмены или тайм-аута поток в `ThreadBackend` дорабатывает текущую операцию в фоне; для жёсткого прерывания используется `SubprocessBackend`.
3. **Отдельный процесс на задание.** В `SubprocessBackend` каждый запуск поднимает дочерний процесс и заново собирает реестр анализаторов, поэтому он дороже на коротких задачах.
4. **Учебная аутентификация.** Токены задаются локальным JSON-файлом без управления аккаунтами, сроков жизни и отзыва токенов.
5. **Параметры конфигурации и БД.** Конфигурация анализа задаёт единый контекст выполнения, а проверка триггера запрета `UPDATE` для сдач относится к PostgreSQL.
6. **Синтетический характер замеров.** Показатели скорости зависят от окружения, СУБД и модели нагрузки и не заменяют проверку на реальном трафике.