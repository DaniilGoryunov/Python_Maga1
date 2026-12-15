from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from .dto import parse_submission
from .errors import SubmissionError
from .hashing import submission_hash
from .models import Submission
from .repositories import SubmissionRepository
from .sources import SourceRecord


@dataclass(frozen=True, slots=True)
class IntakeResult:
    status: Literal["accepted", "duplicate"]
    submission: Submission


@dataclass(slots=True)
class ImportReport:
    accepted: list[str] = field(default_factory=list)
    duplicate: list[str] = field(default_factory=list)
    errors: list[dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {"accepted": self.accepted, "duplicate": self.duplicate, "errors": self.errors}


class IntakeService:
    def __init__(self, repository: SubmissionRepository) -> None:
        self._repository = repository

    def accept(self, submission: Submission) -> IntakeResult:
        existing = self._repository.get(submission.submission_id)
        if existing is None:
            self._repository.add(submission)
            return IntakeResult("accepted", submission)
        if submission_hash(existing) == submission_hash(submission):
            return IntakeResult("duplicate", existing)
        raise SubmissionError(
            "conflict", "submission_id",
            "сдача с этим id уже принята с другим содержимым; новая версия требует нового submission_id",
        )

    def accept_payload(self, raw: object) -> IntakeResult:
        return self.accept(parse_submission(raw))

    def import_records(self, records: Iterable[SourceRecord]) -> ImportReport:
        report = ImportReport()
        for record in records:
            try:
                if record.error is not None:
                    raise record.error
                result = self.accept_payload(record.raw)
            except SubmissionError as exc:
                report.errors.append({"line": record.line_no, **exc.to_dict()})
                continue
            target = report.accepted if result.status == "accepted" else report.duplicate
            target.append(result.submission.submission_id)
        return report
