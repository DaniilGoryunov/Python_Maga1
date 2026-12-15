# ЛР 4 — Надёжность сервиса и релиз

**Выполнил:** Горюнов Даниил · **Группа:**М8О-102СВ
**Траектория:** Backend · **Уровень:** основной · **Релиз:** тег `release-1.0`

## Этап А — отказы и восстановление

### Классификация ошибок и повторы (`retry.py`)

| Ошибка | Код | Класс | Повтор |
|---|---|---|---|
| `AnalysisFailure` (некорректный отчёт, ошибка анализатора) | `analyzer_error` | permanent | нет |
| `SubmissionError` (неверная схема) | `invalid_input` | permanent | нет |
| `ConnectionError`, `TransientError` | `adapter_unavailable` | transient | да |
| `TimeoutError` адаптера | `adapter_timeout` | transient | да |
| `OperationalError` SQLAlchemy (БД, commit) | `db_unavailable` | transient | да |
| прочее | `internal_error` | permanent | нет |

`RetryPolicy(max_attempts=3, base_delay_s=0.2, max_delay_s=5)`: задержка перед попыткой n+1 —
`uniform(0, min(max, base·2^(n-1)))` (экспоненциальный backoff с полным jitter). Генератор `random.Random`
и функция `sleep` передаются в `JobService`, поэтому в тестах задержки детерминированы и не ждут реально.
Лимит попыток общий для задания и сохраняется между рестартами (попытки лежат в `job_attempts`).

### Идемпотентная запись результата

Тайм-аут не гарантирует, что операция не выполнилась, поэтому запись результата повторяема:
`complete()` делает `UPDATE ... WHERE status='running'` и вставку отчёта в одной транзакции,
а `analysis_reports.job_id` уникален. Повторная запись возвращает `False` и второго отчёта не создаёт
(тест `test_repeated_result_write_is_idempotent`).

### Аварии в двух точках и восстановление

Точки задаются хуком `crash` (в тестах задача «замирает», в Docker — `SCHOOL_CRASH_POINT` завершает процесс
через `os._exit(70)`). При старте сервис делает startup-проход `JobStore.recover()` в фоне: процесс уже отвечает
на `/health/live`, а `/health/ready` и постановка заданий дают 503 (`starting`, `not_ready`), пока проход
не закончен (тест `test_not_ready_until_recovery_finishes`):

| Где упал процесс | Что в БД | Политика восстановления |
|---|---|---|
| после вычисления, до сохранения (`after_compute`) | job `running`, попытка открыта, отчёта нет | попытка → `interrupted/crash`, job → `queued`, новая попытка |
| после сохранения, до подтверждения (`after_save`) | job `succeeded`, отчёт есть, попытка открыта | попытка → `succeeded/ack_recovered`, анализ не повторяется |

История попыток не перезаписывается; канонический отчёт — один на задание.

Проверка в Docker Compose с PostgreSQL (`scripts/crash_demo.ps1`, 14.12.2026):

```text
after_compute: school-lab4-api-1 Exited (70)
  {"event": "requeued_after_crash", "job_id": "0bef9347-..."}
  {"event": "job_succeeded", "attempt_no": 2, "status": "succeeded", "duration_ms": 661, ...}
  попытки: 1 interrupted/crash, 2 succeeded; канонических отчётов: 1
after_save:    school-lab4-api-1 Exited (70)
  {"event": "ack_recovered", "job_id": "3cb2d204-..."}
  попытки: 1 succeeded/ack_recovered; канонических отчётов: 1
```

### Журнал и сводка

`observability.py` пишет одну JSON-строку на событие с полями `correlation_id`, `job_id`, `attempt_no`,
`status`, `duration_ms`, `error_code`, `analyzer_id`, `analyzer_version`. Список полей закрыт:
`log_event` отклоняет другие поля, поэтому код сдачи, текст, токены и сообщения исключений в журнал не попадают
(тест передаёт адаптеру ошибку с «секретом» и проверяет, что его нет в журнале).
`correlation_id` берётся из заголовка `X-Correlation-ID` или создаётся при постановке.
По журналу видно проблемное задание и причину (`attempt_failed` с `error_code`).

`GET /diagnostics` (преподаватель): задания по статусам, число попыток и повторов, ошибки попыток,
медиана и максимум длительности. Отдельная платформа мониторинга не используется.

### Backend: недоступность БД, ошибка commit, повтор запроса, readiness/liveness

- **БД недоступна:** `/health/ready` → 503 `db_unavailable`, `/health/live` → 200; запросы API → 503
  `db_unavailable`; после возврата БД тот же запрос проходит (тест `test_liveness_vs_readiness_and_db_unavailable`).
- **Ошибка commit:** `OperationalError` при сохранении — временная, попытка повторяется, отчёт один
  (`test_commit_error_is_retried_without_duplicate`).
- **Повтор запроса** с тем же `idempotency_key` возвращает тот же job (ЛР 3, тесты сохранены).
- **Один экземпляр:** очередь и восстановление живут в процессе API; запуск двух экземпляров на одну БД
  не поддерживается (оба выполнили бы startup-проход).

## Этап Б — релиз и ручной разбор

- **TeacherDecision** — отдельная таблица `teacher_decisions` (`decision_id`, `report_id`, `teacher_id`,
  `outcome`, `rationale`, `created_at`). Решение создаёт только `POST /reports/{id}/decisions`
  от преподавателя этого задания. Анализатор решений не создаёт (тест `test_analyzer_never_creates_decisions`).
- `outcome`: `no_issue`, `needs_clarification`, `policy_violation`; для `policy_violation` обязательно
  непустое `rationale` (422 иначе); score его не заполняет.
- Решения только добавляются: два решения по отчёту хранятся как история (тест `test_end_to_end_decision_flow`).
- Студент через `GET /submissions/{id}/feedback` видит свои отчёты (пояснения и номера строк) и решения
  без `teacher_id`; чужой студент и чужой преподаватель получают 404, студент при попытке решить — 403.
- **Релиз:** `Dockerfile` (python:3.13-slim, непривилегированный пользователь), `docker-compose.yml`
  (api + postgres:16, healthcheck обоих, миграции при старте api), `.env.example` без реальных значений.

Демонстрационный сценарий `scripts/demo.py` выполнен против Compose (PostgreSQL, пул процессов):
201 сдача → 202 задание → `succeeded` → преподаватель видит основания → 201 решение `no_issue` →
студент получает обратную связь с решением → сводка `{"succeeded": 1}, retries 0`.

## Команды проверки

```powershell
python -m pytest -q                       # 77 passed
docker compose up -d --build --wait
python scripts/demo.py --student change-me-student-01 --teacher change-me-teacher-01
.\scripts\crash_demo.ps1 -Point after_compute
.\scripts\crash_demo.ps1 -Point after_save
```

Проверено тестами: аварии в двух точках, исчерпание повторов, permanent ошибка без повтора, недоступная
зависимость, недоступная БД, ошибка commit, повторная запись результата, отсутствие секретов в журнале,
анализатор не создаёт TeacherDecision, чужой пользователь не читает отчёт и не принимает решение,
история решений, readiness/liveness. Миграции Alembic применены на PostgreSQL в Compose и на SQLite в тесте.

## Проверка воспроизводимости другим человеком

> TODO (сделать перед сдачей): попросить одногруппника на чистой машине выполнить раздел «Запуск релиза»
> из README и записать сюда его команды и вывод `demo.py`.

## Ограничения

- **Масштаб:** один экземпляр API, очередь в памяти процесса, лимит 3 параллельных задания;
  нагрузка проверялась на десятках заданий.
- **Модель доступа:** учебные токены из окружения без ротации и хеширования; не управление аккаунтами.
- **Исполнение кода:** код сдач никогда не запускается; безопасного исполнения (песочницы) в системе нет.
- **Выводы анализатора:** score и совпадение шаблона — сигнал для ручного разбора, а не доказательство
  нарушения; решение принимает только преподаватель.
- Отменённая или просроченная функция в пуле процессов дорабатывает вызов; её результат отбрасывается.
- Это учебный прототип, а не production-система.

## Запуск релиза (Docker Compose)

Нужен Docker Desktop. Из папки `ЛР 4`:

```powershell
Copy-Item .env.example .env          # затем замените значения в .env
docker compose up -d --build --wait  # db + api; миграции применяются при старте api
python scripts/demo.py --base http://localhost:8040 --student change-me-student-01 --teacher change-me-teacher-01
```

`demo.py` использует только стандартную библиотеку Python. Он проходит весь сценарий и печатает ответы API.
Если в `.env` вы поменяли токены, передайте их в `--student` и `--teacher`.

Авария и восстановление (две точки):

```powershell
.\scripts\crash_demo.ps1 -Point after_compute   # сбой после вычисления, до сохранения
.\scripts\crash_demo.ps1 -Point after_save      # сбой после сохранения, до подтверждения попытки
```

Остановка: `docker compose down` (данные остаются в томе `pgdata`), `docker compose down -v` — вместе с данными.

## Тесты (без Docker)

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[test]"
.\.venv\Scripts\python -m pytest -q
```

Тесты используют SQLite (aiosqlite) во временных папках; PostgreSQL проверяется запуском Compose.

## Настройки

Все секреты задаются окружением (`.env`, в git не попадает). Файл `.env.example` содержит только заглушки.

| Переменная | Смысл |
|---|---|
| `POSTGRES_PASSWORD` | пароль БД (Compose) |
| `SCHOOL_AUTH_TOKENS` | JSON: токен → `{"user_id", "role": student/teacher}` |
| `SCHOOL_DATABASE_URL` | адрес БД (Compose собирает его сам) |
| `SCHOOL_CONCURRENCY_LIMIT`, `SCHOOL_QUEUE_LIMIT`, `SCHOOL_JOB_TIMEOUT_S` | лимиты исполнителя |
| `SCHOOL_MAX_ATTEMPTS` | попыток для временных ошибок (по умолчанию 3) |
| `SCHOOL_POOL` | `thread` или `process` (в Compose — `process`) |
| `SCHOOL_CRASH_POINT` | только для демонстрации: `after_compute` / `after_save` |

## Маршруты

| Метод и путь | Кто | Ответ |
|---|---|---|
| `GET /health/live` | все | 200, если процесс жив |
| `GET /health/ready` | все | 200 — готов принимать задания; 503 — идёт старт или БД недоступна |
| `POST /submissions` | студент | 201 / 200 дубликат / 409 конфликт / 422 / 403 чужой `student_id` |
| `POST /submissions/{id}/analysis` | владелец, преподаватель задания | 202; заголовок `X-Correlation-ID` необязателен; во время старта — 503 `not_ready` |
| `GET /jobs/{id}`, `GET /jobs/{id}/attempts` | владелец, преподаватель задания | состояние и история попыток |
| `POST /jobs/{id}/cancel` | владелец, преподаватель задания | 200; завершённое — 409 |
| `GET /submissions/{id}/reports` | владелец, преподаватель задания | отчёты анализа |
| `POST /reports/{id}/decisions` | преподаватель задания | 201; `policy_violation` без обоснования — 422; студент — 403 |
| `GET /reports/{id}/decisions` | владелец, преподаватель задания | история решений |
| `GET /submissions/{id}/feedback` | владелец, преподаватель задания | пояснения анализа и решения преподавателя |
| `GET /diagnostics` | преподаватель | задания по статусам, попытки, повторы, длительность |

Чужое и несуществующее неотличимы (404). Недоступная БД — 503 `db_unavailable`.

## Схема данных

```text
assignments(assignment_id PK, teacher_id, allowed_template, requirements)
submissions(submission_id PK, student_id, assignment_id FK, ..., submission_hash)       -- только вставка
analysis_jobs(job_id PK, submission_id FK, submission_hash, analyzer_id, config_hash,
              idempotency_key UNIQUE, status, attempt_no, error_code, correlation_id, timestamps)
job_attempts(job_id FK, attempt_no, UNIQUE(job_id, attempt_no), status, error_code, duration_ms)
analysis_reports(report_id PK, job_id FK UNIQUE, findings JSON, review_required, ...)   -- один на job
teacher_decisions(decision_id PK, report_id FK, teacher_id, outcome, rationale, created_at) -- только вставка
```

Миграции: `alembic/versions/0001_jobs_and_reports.py`, `0002_attempts_decisions_correlation.py`.

## Переходы задания

```text
queued ──worker──> running ──отчёт+статус одной транзакцией──> succeeded
  │                  ├── permanent ошибка / исчерпаны повторы ──> failed
  │                  ├── тайм-аут ──> timed_out
  │                  ├── отмена ──> cancelled
  │                  └── авария до сохранения → рестарт ──> queued (новая попытка)
  └── отмена до старта ──> cancelled
```

Попытка (`job_attempts`): `running → succeeded | failed | timed_out | cancelled | interrupted`;
открытая попытка у уже `succeeded` задания (авария после сохранения) закрывается как `succeeded/ack_recovered`.
