from __future__ import annotations

import asyncio

from school_backend.db import Base, make_engine, make_sessionmaker
from school_backend.dto import parse_submission
from school_backend.jobs import run_analyzer
from school_backend.models import Assignment

from .conftest import RAW, TEMPLATE

ASSIGNMENT = Assignment("assignment-01", TEMPLATE, ("Есть функция solve",))


def submission(sid: str, student: str = "student-01"):
    return parse_submission(dict(RAW, submission_id=sid, student_id=student))


async def make_store(path, **store_kwargs):
    from school_backend.store import JobStore

    engine = make_engine(f"sqlite+aiosqlite:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    store = JobStore(make_sessionmaker(engine), **store_kwargs)
    await store.upsert_assignments([(ASSIGNMENT, "teacher-01")])
    return engine, store


class ControlledAnalysis:
    def __init__(self, *, wait_for_release: bool = False, reach: int | None = None) -> None:
        self.modes: dict[str, str] = {}
        self.active = 0
        self.max_active = 0
        self.calls = 0
        self.release = asyncio.Event()
        if not wait_for_release:
            self.release.set()
        self.started = asyncio.Event()
        self.reached = asyncio.Event()
        self._reach = reach

    async def __call__(self, analyzer_id, sub, assignment):
        self.calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.started.set()
        if self._reach is not None and self.active >= self._reach:
            self.reached.set()
        try:
            mode = self.modes.get(sub.submission_id, "ok")
            if mode == "hang":
                await asyncio.Event().wait()
            if mode == "fail":
                raise ConnectionError("адаптер недоступен")
            await self.release.wait()
            return run_analyzer(analyzer_id, sub, assignment)
        finally:
            self.active -= 1
