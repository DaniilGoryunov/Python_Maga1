from __future__ import annotations


class SubmissionError(Exception):
    def __init__(self, code: str, field: str, message: str) -> None:
        super().__init__(f"{code}: {field}: {message}")
        self.code = code
        self.field = field
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "field": self.field, "message": self.message}


class AnalysisFailure(Exception):
    pass


class ConfigError(Exception):
    pass


class NotFound(Exception):
    pass


class Forbidden(Exception):
    pass


class IdempotencyConflict(Exception):
    pass


class InvalidTransition(Exception):
    pass


class QueueFull(Exception):
    pass


class NotReady(Exception):
    pass
