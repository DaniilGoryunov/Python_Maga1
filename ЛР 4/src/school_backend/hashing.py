from __future__ import annotations

import hashlib
import json
from dataclasses import asdict

from .models import Submission


def stable_hash(payload: object) -> str:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def submission_hash(submission: Submission) -> str:
    return stable_hash(asdict(submission))
