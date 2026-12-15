from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from .executor import ExecutorConfig


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str = "sqlite+aiosqlite:///./school.sqlite3"
    auth_tokens_file: str = "config/auth_tokens.example.json"
    assignments_file: str = "config/assignments.json"
    executor: ExecutorConfig = ExecutorConfig()
    pool: Literal["thread", "process"] = "thread"
    create_schema: bool = True

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Settings:
        pool = env.get("SCHOOL_POOL", "thread")
        if pool not in ("thread", "process"):
            raise ValueError("SCHOOL_POOL: thread или process")
        default = cls()
        return cls(
            database_url=env.get("SCHOOL_DATABASE_URL", default.database_url),
            auth_tokens_file=env.get("SCHOOL_AUTH_TOKENS_FILE", default.auth_tokens_file),
            assignments_file=env.get("SCHOOL_ASSIGNMENTS_FILE", default.assignments_file),
            executor=ExecutorConfig(
                concurrency_limit=int(env.get("SCHOOL_CONCURRENCY_LIMIT", "3")),
                queue_limit=int(env.get("SCHOOL_QUEUE_LIMIT", "20")),
                timeout_s=float(env.get("SCHOOL_JOB_TIMEOUT_S", "30")),
            ),
            pool=pool,  # type: ignore[arg-type]
            create_schema=env.get("SCHOOL_CREATE_SCHEMA", "1") == "1",
        )
