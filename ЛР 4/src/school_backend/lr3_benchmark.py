from __future__ import annotations

import argparse
import asyncio
import io
import json
import platform
import statistics
import sys
import tempfile
import time
import tokenize
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

from .auth import Principal
from .db import Base, make_engine, make_sessionmaker
from .dto import parse_submission
from .executor import ExecutorConfig
from .jobs import JobService, run_analyzer
from .models import AnalysisReport, Assignment, Submission
from .store import JobStore

JOBS = 20
STUDENT = Principal("student-01", "student")
ASSIGNMENT = Assignment("assignment-01", "")
CPU_CODE = "def f(x):\n    return [i * x for i in range(10) if i % 2]\n" * 2000


def cpu_work(analyzer_id: str, submission: Submission, assignment: Assignment) -> AnalysisReport:
    sum(1 for _ in tokenize.generate_tokens(io.StringIO(CPU_CODE).readline))
    return run_analyzer(analyzer_id, submission, assignment)


def make_adapter(kind: str, pool: Executor | None):
    async def io_adapter(analyzer_id, sub, assignment):
        await asyncio.sleep(0.05)
        return run_analyzer(analyzer_id, sub, assignment)

    async def cpu_adapter(analyzer_id, sub, assignment):
        if pool is None:
            return cpu_work(analyzer_id, sub, assignment)
        return await asyncio.get_running_loop().run_in_executor(pool, cpu_work, analyzer_id, sub, assignment)

    return io_adapter if kind == "io" else cpu_adapter


async def one_run(kind: str, limit: int, pool_kind: str | None) -> dict[str, float]:
    with tempfile.TemporaryDirectory() as tmp:
        engine = make_engine(f"sqlite+aiosqlite:///{Path(tmp) / 'bench.sqlite3'}")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        store = JobStore(make_sessionmaker(engine))
        await store.upsert_assignments([(ASSIGNMENT, "teacher-01")])
        pool: Executor | None = None
        if pool_kind == "thread":
            pool = ThreadPoolExecutor(limit)
        elif pool_kind == "process":
            pool = ProcessPoolExecutor(limit)
        service = JobService(store, make_adapter(kind, pool), ExecutorConfig(limit, JOBS, 60))
        await service.start()
        raw = {"schema_version": 1, "student_id": "student-01", "assignment_id": "assignment-01",
               "submitted_at": "2026-11-01T10:00:00+03:00", "text": "t", "code": "print(1)\n",
               "template_id": None,
               "ai_declaration": {"used": False, "tool": None, "purpose": None, "verified_by_student": True}}
        ids = []
        for i in range(JOBS):
            sub = parse_submission(dict(raw, submission_id=f"b-{i}"))
            await store.add_submission(sub)
        if pool is not None and pool_kind == "process":
            await asyncio.gather(*[asyncio.get_running_loop().run_in_executor(pool, int, "1")
                                   for _ in range(limit)])
        start = time.perf_counter()
        for i in range(JOBS):
            job, _ = await service.enqueue(STUDENT, f"b-{i}", "length", f"bench-{i}")
            ids.append(job.job_id)
        await service.executor.drain()
        wall = time.perf_counter() - start
        statuses = [(await store.get_job(j)).status for j in ids]
        await service.stop()
        if pool is not None:
            pool.shutdown()
        await engine.dispose()
    return {"wall_s": wall, "throughput_jobs_s": JOBS / wall,
            "errors": sum(s != "succeeded" for s in statuses)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="school-backend-lr3-bench")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", default="results/lr3_benchmark.json")
    args = parser.parse_args(argv)
    modes = [("io", 1, None), ("io", 3, None),
             ("cpu", 1, None), ("cpu", 3, "thread"), ("cpu", 3, "process")]
    rows = []
    for kind, limit, pool in modes:
        runs = [asyncio.run(one_run(kind, limit, pool)) for _ in range(args.repeats)]
        row = {"load": kind, "concurrency_limit": limit, "pool": pool or "-", "jobs": JOBS,
               "repeats": args.repeats}
        for key in runs[0]:
            row[key + "_median"] = round(statistics.median(r[key] for r in runs), 3)
        rows.append(row)
        print(row)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"environment": {"python": sys.version.split()[0], "platform": platform.platform()},
                               "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
