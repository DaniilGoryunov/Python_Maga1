from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator

from .errors import SubmissionError
from .models import AIDeclaration, Submission

SUPPORTED_SCHEMA_VERSION = 1


class DeclarationInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    used: bool
    tool: str | None
    purpose: str | None
    verified_by_student: bool

    @field_validator("tool", "purpose")
    @classmethod
    def nonempty_or_null(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("допускается непустая строка либо null")
        return value

    @model_validator(mode="after")
    def tool_and_purpose_when_used(self) -> DeclarationInput:
        if self.used and (self.tool is None or self.purpose is None):
            raise ValueError("при used=true обязательны tool и purpose")
        return self


class SubmissionInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: int
    submission_id: str
    student_id: str
    assignment_id: str
    submitted_at: str
    text: str
    code: str
    template_id: str | None
    ai_declaration: DeclarationInput

    @field_validator("schema_version")
    @classmethod
    def supported_version(cls, value: int) -> int:
        if value != SUPPORTED_SCHEMA_VERSION:
            raise ValueError(f"поддерживается версия схемы {SUPPORTED_SCHEMA_VERSION}")
        return value

    @field_validator("submission_id", "student_id", "assignment_id")
    @classmethod
    def nonempty_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("ожидается непустая строка")
        return value

    @field_validator("template_id")
    @classmethod
    def nonempty_template(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("допускается непустая строка либо null")
        return value

    @field_validator("submitted_at")
    @classmethod
    def aware_timestamp(cls, value: str) -> str:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("ожидается дата ISO 8601") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("требуется часовой пояс")
        return value

    @model_validator(mode="after")
    def text_or_code(self) -> SubmissionInput:
        if not self.text.strip() and not self.code.strip():
            raise ValueError("text или code должны быть непустыми")
        return self

    def to_domain(self) -> Submission:
        d = self.ai_declaration
        return Submission(
            schema_version=self.schema_version,
            submission_id=self.submission_id,
            student_id=self.student_id,
            assignment_id=self.assignment_id,
            submitted_at=self.submitted_at,
            text=self.text,
            code=self.code,
            template_id=self.template_id,
            ai_declaration=AIDeclaration(d.used, d.tool, d.purpose, d.verified_by_student),
        )


def _to_submission_error(exc: ValidationError) -> SubmissionError:
    first = exc.errors()[0]
    loc = tuple(str(part) for part in first["loc"])
    field = ".".join(loc) or "submission"
    message = str(first.get("ctx", {}).get("error", first["msg"]))
    if loc == ("schema_version",) and first["type"] == "value_error":
        return SubmissionError("unsupported_version", field, message)
    if first["type"] == "extra_forbidden":
        return SubmissionError("schema_error", field, "неизвестное поле не допускается")
    if first["type"] == "missing":
        return SubmissionError("schema_error", field, "обязательное поле отсутствует")
    return SubmissionError("schema_error", field, message)


def parse_submission(raw: object) -> Submission:
    try:
        return SubmissionInput.model_validate(raw).to_domain()
    except ValidationError as exc:
        raise _to_submission_error(exc) from exc
