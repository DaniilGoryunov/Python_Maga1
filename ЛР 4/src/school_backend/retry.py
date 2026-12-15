from __future__ import annotations

import random
from dataclasses import dataclass

from sqlalchemy.exc import OperationalError

from .errors import AnalysisFailure, SubmissionError


class TransientError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class ErrorInfo:
    code: str
    transient: bool


def classify(exc: BaseException) -> ErrorInfo:
    match exc:
        case AnalysisFailure():
            return ErrorInfo("analyzer_error", False)
        case SubmissionError():
            return ErrorInfo("invalid_input", False)
        case TimeoutError():
            return ErrorInfo("adapter_timeout", True)
        case TransientError() | ConnectionError():
            return ErrorInfo("adapter_unavailable", True)
        case OperationalError():
            return ErrorInfo("db_unavailable", True)
        case _:
            return ErrorInfo("internal_error", False)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay_s: float = 0.2
    max_delay_s: float = 5.0

    def delay(self, attempt_no: int, rng: random.Random) -> float:
        cap = min(self.max_delay_s, self.base_delay_s * 2 ** (attempt_no - 1))
        return rng.uniform(0, cap)
