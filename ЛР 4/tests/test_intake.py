from __future__ import annotations

import copy

import pytest

from school_backend.dto import parse_submission
from school_backend.errors import SubmissionError
from school_backend.intake import IntakeService
from school_backend.repositories import InMemorySubmissionRepository
from school_backend.sources import JSONLSource

from .conftest import DATA


def test_valid_payload_becomes_domain_object(raw):
    sub = parse_submission(raw)
    assert sub.submission_id == "sub-001"
    assert sub.code == raw["code"]
    assert sub.ai_declaration.used is False


@pytest.mark.parametrize(
    ("change", "code", "field"),
    [
        ({"schema_version": True}, "schema_error", "schema_version"),
        ({"schema_version": 2}, "unsupported_version", "schema_version"),
        ({"code": 123}, "schema_error", "code"),
        ({"submitted_at": "2026-10-01T10:00:00"}, "schema_error", "submitted_at"),
        ({"submitted_at": "вчера"}, "schema_error", "submitted_at"),
        ({"student_id": "  "}, "schema_error", "student_id"),
        ({"studnet_id": "x"}, "schema_error", "studnet_id"),
        ({"text": " ", "code": "\n"}, "schema_error", "submission"),
        ({"ai_declaration": {"used": True, "tool": None, "purpose": None, "verified_by_student": True}},
         "schema_error", "ai_declaration"),
        ({"ai_declaration": {"used": "false", "tool": None, "purpose": None, "verified_by_student": True}},
         "schema_error", "ai_declaration.used"),
    ],
)
def test_invalid_payload_gives_explainable_error_and_keeps_input(raw, change, code, field):
    raw.update(change)
    before = copy.deepcopy(raw)
    with pytest.raises(SubmissionError) as info:
        parse_submission(raw)
    assert (info.value.code, info.value.field) == (code, field)
    assert info.value.message
    assert raw == before


def test_missing_field(raw):
    del raw["student_id"]
    with pytest.raises(SubmissionError) as info:
        parse_submission(raw)
    assert info.value.field == "student_id"


def test_duplicate_does_not_grow_and_conflict_does_not_overwrite(raw):
    repo = InMemorySubmissionRepository()
    service = IntakeService(repo)
    assert service.accept_payload(raw).status == "accepted"
    assert service.accept_payload(copy.deepcopy(raw)).status == "duplicate"
    assert repo.count() == 1

    changed = dict(raw, text="Другой текст")
    with pytest.raises(SubmissionError) as info:
        service.accept_payload(changed)
    assert info.value.code == "conflict"
    assert repo.get("sub-001").text == raw["text"]


def test_import_continues_after_broken_line():
    service = IntakeService(InMemorySubmissionRepository())
    with JSONLSource(DATA / "invalid_submissions.jsonl").open() as records:
        report = service.import_records(records)
    assert report.accepted == ["sub-001"]
    codes = [(e["line"], e["code"]) for e in report.errors]
    assert (2, "invalid_json") in codes
    assert (5, "conflict") in codes
    assert len(report.errors) == 6


def test_public_import():
    service = IntakeService(InMemorySubmissionRepository())
    with JSONLSource(DATA / "submissions.jsonl").open() as records:
        report = service.import_records(records)
    assert report.to_dict() == {"accepted": ["sub-001", "sub-002", "sub-003"], "duplicate": ["sub-001"], "errors": []}
