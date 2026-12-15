from __future__ import annotations

import copy
from pathlib import Path

import pytest

from school_backend.models import Assignment

DATA = Path(__file__).resolve().parents[1] / "data"
TEMPLATE = "import sys\nfrom typing import Iterable\n"

RAW = {
    "schema_version": 1,
    "submission_id": "sub-001",
    "student_id": "student-01",
    "assignment_id": "assignment-01",
    "submitted_at": "2026-10-01T10:00:00+03:00",
    "text": "Отчёт\n\nвторая строка",
    "code": TEMPLATE + "\ndef solve(values):\n    return sum(values)\n",
    "template_id": "tpl-01",
    "ai_declaration": {"used": False, "tool": None, "purpose": None, "verified_by_student": True},
}


@pytest.fixture
def raw() -> dict:
    return copy.deepcopy(RAW)


@pytest.fixture
def assignment() -> Assignment:
    return Assignment("assignment-01", TEMPLATE, ("Есть функция solve",))
