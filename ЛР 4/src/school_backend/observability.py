from __future__ import annotations

import json
import logging
import sys

LOGGER_NAME = "school.jobs"
FIELDS = ("event", "correlation_id", "job_id", "attempt_no", "status", "duration_ms", "error_code",
          "analyzer_id", "analyzer_version")

logger = logging.getLogger(LOGGER_NAME)


def log_event(event: str, **fields: object) -> None:
    unknown = set(fields) - set(FIELDS)
    if unknown:
        raise ValueError(f"поля вне списка журнала: {sorted(unknown)}")
    logger.info(event, extra={"fields": {"event": event, **fields}})


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {"ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"), "level": record.levelname,
                   **getattr(record, "fields", {"event": record.getMessage()})}
        return json.dumps(payload, ensure_ascii=False)


def configure_logging() -> None:
    if any(isinstance(h.formatter, JsonFormatter) for h in logger.handlers):
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
