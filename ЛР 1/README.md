# ЛР 1 — Приём работ и расширяемые анализаторы

**Выполнил:** Горюнов Даниил · **Группа:** М8О-102СВ
**Траектория:** Backend · **Уровень:** основной + углубление «проверка конфигурации до первого запроса»

## Этап А — приём и валидация

- Вход описан Pydantic-моделями `SubmissionInput` и `DeclarationInput` с `strict=True` и `extra="forbid"`:
  строка `"1"` не превращается в число, `"false"` — в bool, опечатка `studnet_id` даёт ошибку.
- Дополнительные правила — валидаторами: непустые id, дата ISO 8601 обязательно с часовым поясом,
  непустой `text` или `code`, при `used=true` обязательны `tool` и `purpose`, версия схемы 1.
- `SubmissionInput.to_domain()` переводит DTO в доменный `Submission` (frozen dataclass). Ошибки Pydantic
  на границе переводятся в `SubmissionError(code, field, message)`: домен не зависит ни от Pydantic, ни от HTTP.
- `IntakeService`: тот же `submission_id` с тем же SHA-256 → `duplicate` (число сдач не растёт),
  с другим содержимым → `conflict` (исходная запись не перезаписывается). Репозиторий in-memory.
- Импорт JSONL продолжает работу после битой строки; ошибка попадает в отчёт с номером строки.

## Этап Б — контракты и расширения

- `Analyzer` — `Protocol` с `analyze(submission, context) -> AnalysisReport`; в отчёте `analyzer_id`, `analyzer_version`, `config_hash`.
- `LengthAnalyzer` считает непустые строки, `score=null`, evidence — номера исходных строк.
- `TemplateAnalyzer` ищет точные строки разрешённого шаблона и пишет, что совпадение разрешено.
- `AnalysisService` берёт анализатор из `AnalyzerRegistry` по имени — ветвлений по классам нет.
  Результат проверяется `validate_report`: связь с версией сдачи, конфигурация, диапазон score, границы evidence.
- Источники `JSONLSource` и `InMemorySource` проходят один контрактный тест. В тесте сервис получает
  in-memory источник вместо файла.
- Зависимости собирает `build_application(AppConfig)`; глобального изменяемого контейнера нет.

**Протокол или наследование.** Анализатору не нужно наследоваться от базового класса: достаточно иметь
`analyzer_id`, `analyzer_version` и `analyze`. Это структурная типизация — сторонний плагин не зависит от нашего
пакета. Наследование навязало бы общий код и связало бы иерархии.

**Где валидация.** Только на границе (`dto.parse_submission`). Аннотации типов в Python не проверяются во время
выполнения, поэтому внешний JSON проверяет Pydantic в strict-режиме. Пользователь видит `SubmissionError`
с полями `code/field/message` и `AnalysisFailure`; внутренние исключения плагина оборачиваются в `AnalysisFailure`.

**Кто управляет ресурсом.** Файлом владеет `JSONLSource.open()` (контекстный менеджер). Тест подменяет `opener`
и проверяет, что файл закрыт и после досрочного выхода, и после исключения.

## Углубление и его эффект

`build_application` проверяет конфигурацию при сборке: неизвестное имя анализатора, повтор анализатора,
повтор `assignment_id`, несовпадение `analyzer_id` у фабрики. Ошибка — `ConfigError` при старте, а не первому
пользователю. В тесте `test_bad_config_fails_before_first_request` неверная конфигурация не собирается.

## Защита: третий анализатор

`DeclarationAnalyzer` (непустая AI-декларация при `used=true`) подключается одной строкой в
`AVAILABLE_ANALYZERS` или передачей фабрики в `build_application(..., factories=...)`. `AnalysisService` не меняется
(тест `test_third_analyzer_without_changing_service`).

## Команды проверки и результаты

```powershell
python -m pip install -e ".[test]"
python -m pytest -q                                   # 27 passed
school-backend import data/submissions.jsonl          # accepted: sub-001..003, duplicate: sub-001
school-backend import data/invalid_submissions.jsonl  # 1 accepted, 6 errors
```

Ошибки негативного файла: `invalid_json` (строка 2), пустой `student_id` (3), неизвестное поле (4),
`conflict` (5), дата без часового пояса (6), `schema_version` строкой (7).

Покрытые проверки: валидный импорт, битый JSON, неверные типы, отсутствующее и неизвестное поле, дубликат,
конфликт, ошибка анализатора и некорректный отчёт, освобождение файла, диапазоны evidence, неизменность входа.

## Ограничения

- Репозиторий in-memory, данные теряются при выходе (база — в ЛР 3).
- `TemplateAnalyzer` ищет только точное построчное совпадение.
- `LengthAnalyzer` не оценивает правильность решения.

## Установка и проверка (Windows PowerShell)

```powershell
cd "ЛР 1"
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[test]"
.\.venv\Scripts\python -m pytest -q
```

## Запуск

```powershell
.\.venv\Scripts\school-backend import data/submissions.jsonl          # 3 accepted, 1 duplicate
.\.venv\Scripts\school-backend import data/invalid_submissions.jsonl  # 1 accepted, 6 errors
.\.venv\Scripts\school-backend analyze data/submissions.jsonl --analyzer template
.\.venv\Scripts\school-backend analyze data/submissions.jsonl --analyzer declaration
```

## Устройство

| Модуль | Ответственность |
|---|---|
| `dto.py` | Pydantic-модели входа (`strict=True`, `extra="forbid"`) и преобразование в домен; ошибки Pydantic → `SubmissionError` |
| `models.py` | Доменные `frozen` dataclass: `Submission`, `Assignment`, `AnalysisReport`, `Finding`, `Evidence`, `AnalysisContext` |
| `errors.py` | `SubmissionError(code, field, message)`, `AnalysisFailure`, `ConfigError` — без HTTP-статусов |
| `intake.py` | `IntakeService`: accepted / duplicate / conflict, импорт с отчётом по строкам |
| `repositories.py` | `SubmissionRepository` (Protocol) и in-memory реализация |
| `sources.py` | `JSONLSource` (владеет файлом через контекстный менеджер) и `InMemorySource` |
| `analyzers.py` | контракт `Analyzer`, `LengthAnalyzer`, `TemplateAnalyzer`, `DeclarationAnalyzer`, реестр, проверка отчёта |
| `services.py` | `AnalysisService`: выбирает анализатор по имени через реестр |
| `app.py` | сборка зависимостей из `AppConfig`, проверка конфигурации до первого запроса |
| `cli.py` | тонкий адаптер (до появления HTTP в ЛР 3) |

Коды ошибок: `invalid_json` — формат, `schema_error` / `unsupported_version` — схема, `conflict` — идентификатор.
