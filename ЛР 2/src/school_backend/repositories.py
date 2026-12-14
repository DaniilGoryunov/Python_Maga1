from __future__ import annotations

from typing import Protocol

from .models import Submission


class SubmissionRepository(Protocol):
    def get(self, submission_id: str) -> Submission | None: ...
    def add(self, submission: Submission) -> None: ...
    def count(self) -> int: ...


class InMemorySubmissionRepository:
    def __init__(self) -> None:
        self._items: dict[str, Submission] = {}

    def get(self, submission_id: str) -> Submission | None:
        return self._items.get(submission_id)

    def add(self, submission: Submission) -> None:
        if submission.submission_id in self._items:
            raise KeyError(submission.submission_id)
        self._items[submission.submission_id] = submission

    def count(self) -> int:
        return len(self._items)
