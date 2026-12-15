# ЛР 3 — Конкурентная обработка и состояние системы

**Выполнил:** Горюнов Даниил · **Группа:** М8О-102СВ
**Траектория:** Backend · **Уровень:** основной

## Этап А — ограниченный исполнитель

- **AnalysisJob** (`models.py`): `job_id`, `submission_id`, `submission_hash`, `analyzer_id`, `config_hash`,
  `status`, `attempt_no`, `idempotency_key`, `error_code`, `created_at/started_at/finished_at`.
- **Постановка отделена от выполнения.** `JobService.enqueue` записывает job со статусом `queued` и кладёт id в очередь;
  выполняет `JobService.run_job`, который вызывает воркер исполнителя.
- **Лимиты** (`executor.py`). Воркеров ровно `concurrency_limit`, поэтому одновременно идёт не больше заданий.
  Очередь ограничена `queue_limit` через синхронный `reserve()` до записи в БД: переполнение даёт `QueueFull`
  (HTTP 503), задание не создаётся, сдача остаётся в базе.
- **Тайм-аут** — `asyncio.timeout` вокруг каждого задания → статус `timed_out`.
- **Отмена.** До старта: статус в БД `queued → cancelled`, воркер увидит это в `store.start()` и пропустит задание.
  `UPDATE` разрешён только из `queued`: если воркер успел начать, отмена идёт как во время выполнения.
  Во время выполнения: `task.cancel()`; статус `cancelled` пишет воркер после завершения задачи.
  Внутри задачи `CancelledError` не перехватывается.
- **CPU вне event loop.** `PoolAnalysis` вызывает синхронный `analyze` из ЛР 1 через `run_in_executor`
  (пул потоков или процессов, `SCHOOL_POOL`). Модель проекта осталась синхронной, async — только сервисный слой.
- **Остановка.** `stop()` отменяет воркеров, каждый отменяет и дожидается своей задачи: неуправляемых задач
  не остаётся (тест `test_stop_leaves_no_unmanaged_tasks`).
- **Политика ошибок — collect-errors.** Ошибка одного задания пишется в его статус (`failed`, `error_code`),
  остальные продолжают работу.
- **Durability на этапе А:** очередь в памяти процесса. Задания `queued` теряли бы место в очереди при рестарте —
  на этапе Б это закрыто восстановлением из БД.

Ограничение: тайм-аут и отмена прекращают ожидание результата, но уже запущенная функция в потоке
не прерывается (в процессе — тоже до конца вызова). Результат такой функции отбрасывается.

## Этап Б — хранение и интерфейс

- **Схема** (`db.py`, миграция `alembic/versions/0001_jobs_and_reports.py`): `assignments`
  (с `teacher_id`), `submissions`, `analysis_jobs` (уникальный `idempotency_key`),
  `analysis_reports` (уникальный `job_id` — не больше одного отчёта на задание).
- **Граница транзакции.** `JobStore.complete` в одной транзакции переводит job `running → succeeded`
  и вставляет отчёт. Ошибка до commit откатывает оба (тест `test_rollback_when_save_fails`
  с хуком `before_commit`). Если задание уже отменено, `UPDATE ... WHERE status='running'` ничего не меняет
  и отчёт не пишется.
- **Переходы статусов** — условные `UPDATE` (`queued → running`, `queued|running → финальный`),
  поэтому гонка отмены и завершения не даёт двух финальных статусов.
- **После перезапуска** (`JobStore.recover`): `queued` возвращаются в очередь, `running` становятся
  `failed/interrupted`. Повтор — новым ключом; новая попытка получает `attempt_no + 1`, история остаётся.
- **Идемпотентность.** Тот же ключ и те же `submission_hash`, `analyzer_id`, `config_hash` → тот же job (202).
  Тот же ключ с другой нагрузкой → 409. Гонку двух вставок ловит уникальный индекс: при `IntegrityError` job перечитывается.
- **Сдача неизменна:** строка `submissions` только вставляется, повтор с другим содержимым — 409.
- **Доступ.** Учебные токены из файла → `Principal(user_id, role)`. Студент видит свои сдачи,
  преподаватель — сдачи своих заданий. Сдавать может только студент и только от своего `student_id`.
  Недоступный объект неотличим от несуществующего (404).
- **Сессии.** Каждый метод `JobStore` открывает свою `AsyncSession`; между задачами сессии не делятся.
- Доменные исключения (`NotFound`, `IdempotencyConflict`, `QueueFull`…) не знают HTTP;
  статусы назначает `api.py`.

## Измерения (`results/lr3_benchmark.json`)

Нагрузка: 20 заданий ставятся сразу, SQLite во временной папке, медиана 3 повторов.
Python 3.14.7, Windows 10. `io` — ожидание 50 мс на задание; `cpu` — токенизация ~4000 строк на задание.

| Нагрузка | Режим | Время, с | Заданий/с | Ошибок |
|---|---|---|---|---|
| io | последовательно (limit 1) | 1.596 | 12.5 | 0 |
| io | конкурентно (limit 3, asyncio) | 0.869 | 23.0 | 0 |
| cpu | последовательно | 1.026 | 19.5 | 0 |
| cpu | 3 потока | 1.024 | 19.5 | 0 |
| cpu | 3 процесса | 0.851 | 23.5 | 0 |

Выводы: для ожидания ввода-вывода конкурентность через asyncio даёт ×1.8 (не ×3: запись в SQLite идёт
последовательно). Для CPU потоки не ускоряют из-за GIL; процессы дают ×1.2, остальное съедают передача
данных и запись в БД. Наши анализаторы лёгкие, поэтому по умолчанию стоит пул потоков; для тяжёлого
CPU-анализа включается `SCHOOL_POOL=process` (так настроен Compose в ЛР 4).

## Команды проверки

```powershell
python -m pytest -q          # 62 passed
school-backend-lr3-bench
```

Проверено тестами: 20 заданий с лимитом 3, переполнение очереди, отмена до старта и во время работы,
тайм-аут, ошибка адаптера без потери остальных результатов, остановка без висящих задач, повтор
`idempotency_key`, конфликт нагрузки, новая попытка после `failed`, rollback, восстановление после
рестарта, чтение отчёта новым экземпляром приложения, HTTP-доступ: свой отчёт, чужой студент,
преподаватель другого задания, неверный токен. Миграция Alembic применяется и откатывается.

## Ограничения

- Очередь в памяти одного процесса; поддерживается один экземпляр сервиса.
- Тесты гоняются на SQLite; PostgreSQL проверяется в Docker Compose ЛР 4.
- Аутентификация учебная: токены в файле, без ротации и хеширования.

## Установка и тесты (Windows PowerShell)

```powershell
cd "ЛР 3"
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[test]"
.\.venv\Scripts\python -m pytest -q
```

## Запуск API локально (SQLite)

```powershell
.\.venv\Scripts\uvicorn school_backend.api:app --factory --port 8000
```

Схема создаётся при старте (`SCHOOL_CREATE_SCHEMA=1`). Для PostgreSQL схему создаёт Alembic:

```powershell
$env:SCHOOL_DATABASE_URL = "postgresql+psycopg://school:school@localhost:5434/school"
$env:SCHOOL_CREATE_SCHEMA = "0"
.\.venv\Scripts\alembic upgrade head
```

PostgreSQL удобнее поднимать через Docker Compose из ЛР 4: async-psycopg на Windows требует
SelectorEventLoop, в контейнере Linux этого ограничения нет.

## Настройки (переменные окружения)

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `SCHOOL_DATABASE_URL` | `sqlite+aiosqlite:///./school.sqlite3` | адрес БД |
| `SCHOOL_AUTH_TOKENS_FILE` | `config/auth_tokens.example.json` | учебные токены student/teacher |
| `SCHOOL_ASSIGNMENTS_FILE` | `config/assignments.json` | задания и их преподаватели |
| `SCHOOL_CONCURRENCY_LIMIT` | 3 | одновременно выполняемых заданий |
| `SCHOOL_QUEUE_LIMIT` | 20 | ожидающих заданий; сверх лимита — 503 |
| `SCHOOL_JOB_TIMEOUT_S` | 30 | тайм-аут задания |
| `SCHOOL_POOL` | `thread` | пул для анализа: `thread` или `process` |

## Маршруты

Заголовок `Authorization: Bearer <токен>` из `config/auth_tokens.example.json` (демо-значения).

| Метод и путь | Ответ |
|---|---|
| `POST /submissions` | 201 принята, 200 дубликат, 409 конфликт, 422 ошибка схемы, 403 чужой `student_id` |
| `POST /submissions/{id}/analysis` `{"analyzer_id", "idempotency_key"}` | 202 job; повтор ключа — тот же job; другой нагрузкой — 409; очередь полна — 503 |
| `GET /jobs/{id}` | 200 состояние задания |
| `POST /jobs/{id}/cancel` | 200 отменено; уже завершено — 409 |
| `GET /submissions/{id}/reports` | 200 список отчётов |

Чужая сдача и несуществующая дают одинаковый 404.

```powershell
$h = @{ Authorization = "Bearer demo-student-01" }
$sub = Get-Content "..\ЛР 1\data\submissions.jsonl" -TotalCount 1 -Encoding utf8
Invoke-RestMethod -Method Post http://localhost:8000/submissions -Headers $h -Body $sub -ContentType "application/json"
Invoke-RestMethod -Method Post http://localhost:8000/submissions/sub-001/analysis -Headers $h `
  -Body '{"analyzer_id":"length","idempotency_key":"demo-1"}' -ContentType "application/json"
```

## Замеры

```powershell
.\.venv\Scripts\school-backend-lr3-bench    # results/lr3_benchmark.json
```
