from __future__ import annotations

import asyncio
import json
import logging
import random

import pytest
from sqlalchemy.exc import OperationalError

from school_backend.auth import Principal
from school_backend.errors import AnalysisFailure
from school_backend.executor import ExecutorConfig
from school_backend.jobs import JobService, config_hash_for, run_analyzer
from school_backend.observability import LOGGER_NAME, JsonFormatter
from school_backend.retry import RetryPolicy, classify

from .jobs_helpers import ASSIGNMENT, make_store, submission

STUDENT = Principal("student-01", "student")


class ScriptedAnalysis:
    def __init__(self, script: list[BaseException | None] | None = None) -> None:
        self.script = list(script or [])
        self.calls = 0

    async def __call__(self, analyzer_id, sub, assignment):
        self.calls += 1
        outcome = self.script.pop(0) if self.script else None
        if outcome is not None:
            raise outcome
        return run_analyzer(analyzer_id, sub, assignment)


class Sleeps:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def crash_at(point: str, crashed: asyncio.Event):
    async def hook(current: str, job_id: str) -> None:
        if current == point:
            crashed.set()
            await asyncio.Event().wait()

    return hook


async def service_for(store, analysis, **kwargs) -> JobService:
    kwargs.setdefault("sleep", Sleeps())
    service = JobService(store, analysis, ExecutorConfig(), retry=RetryPolicy(max_attempts=3),
                         rng=random.Random(7), **kwargs)
    await service.start()
    return service


async def run_one(store, service, sid="sub-00", key="k"):
    await store.add_submission(submission(sid))
    job, _ = await service.enqueue(STUDENT, sid, "length", key)
    await asyncio.wait_for(service.executor.drain(), 5)
    return await store.get_job(job.job_id)


@pytest.fixture
async def store(tmp_path):
    engine, store = await make_store(tmp_path / "rel.sqlite3")
    yield store
    await engine.dispose()


def test_classification_and_backoff():
    assert classify(AnalysisFailure("x")).transient is False
    assert classify(ConnectionError()).transient is True
    assert classify(TimeoutError()).transient is True
    assert classify(OperationalError("select", {}, Exception("down"))).code == "db_unavailable"
    assert classify(ValueError()).transient is False
    policy = RetryPolicy(max_attempts=5, base_delay_s=0.5, max_delay_s=2.0)
    a = [policy.delay(n, random.Random(3)) for n in range(1, 6)]
    b = [policy.delay(n, random.Random(3)) for n in range(1, 6)]
    assert a == b
    assert all(0 <= d <= min(2.0, 0.5 * 2 ** (n - 1)) for n, d in zip(range(1, 6), a, strict=True))


async def test_permanent_error_is_not_retried(store):
    analysis = ScriptedAnalysis([AnalysisFailure("плохой отчёт")])
    service = await service_for(store, analysis)
    job = await run_one(store, service)
    assert (job.status, job.error_code) == ("failed", "analyzer_error")
    assert analysis.calls == 1
    await service.stop()


async def test_transient_error_retries_are_finite(store):
    sleeps = Sleeps()
    analysis = ScriptedAnalysis([ConnectionError("нет связи")] * 10)
    service = await service_for(store, analysis, sleep=sleeps)
    job = await run_one(store, service)
    assert (job.status, job.error_code) == ("failed", "adapter_unavailable_retries_exhausted")
    assert analysis.calls == 3 and len(sleeps.delays) == 2
    attempts = await store.attempts(job.job_id)
    assert [a["status"] for a in attempts] == ["failed"] * 3
    await service.stop()


async def test_transient_then_success_counts_retries(store):
    analysis = ScriptedAnalysis([TimeoutError(), ConnectionError()])
    service = await service_for(store, analysis)
    job = await run_one(store, service)
    assert job.status == "succeeded"
    assert [a["error_code"] for a in await store.attempts(job.job_id)] == [
        "adapter_timeout", "adapter_unavailable", None]
    summary = await store.summary()
    assert summary["retries"] == 2 and summary["jobs_by_status"] == {"succeeded": 1}
    await service.stop()


async def test_crash_after_compute_before_save(tmp_path):
    path = tmp_path / "crash1.sqlite3"
    engine, store = await make_store(path)
    crashed = asyncio.Event()
    service = await service_for(store, ScriptedAnalysis(), crash=crash_at("after_compute", crashed))
    await store.add_submission(submission("sub-00"))
    job, _ = await service.enqueue(STUDENT, "sub-00", "length", "k")
    await asyncio.wait_for(crashed.wait(), 5)
    await service.stop()
    assert (await store.get_job(job.job_id)).status == "running"
    assert await store.reports_for("sub-00") == []
    await engine.dispose()

    engine, store = await make_store(path)
    analysis = ScriptedAnalysis()
    service = await service_for(store, analysis)
    await asyncio.wait_for(service.executor.drain(), 5)
    assert (await store.get_job(job.job_id)).status == "succeeded"
    assert len(await store.reports_for("sub-00")) == 1
    assert [(a["status"], a["error_code"]) for a in await store.attempts(job.job_id)] == [
        ("interrupted", "crash"), ("succeeded", None)]
    assert analysis.calls == 1
    await service.stop()
    await engine.dispose()


async def test_crash_after_save_before_ack(tmp_path):
    path = tmp_path / "crash2.sqlite3"
    engine, store = await make_store(path)
    crashed = asyncio.Event()
    service = await service_for(store, ScriptedAnalysis(), crash=crash_at("after_save", crashed))
    await store.add_submission(submission("sub-00"))
    job, _ = await service.enqueue(STUDENT, "sub-00", "length", "k")
    await asyncio.wait_for(crashed.wait(), 5)
    await service.stop()
    await engine.dispose()

    engine, store = await make_store(path)
    analysis = ScriptedAnalysis()
    service = await service_for(store, analysis)
    await asyncio.wait_for(service.executor.drain(), 5)
    assert analysis.calls == 0
    assert (await store.get_job(job.job_id)).status == "succeeded"
    assert len(await store.reports_for("sub-00")) == 1
    assert [(a["status"], a["error_code"]) for a in await store.attempts(job.job_id)] == [
        ("succeeded", "ack_recovered")]
    await service.stop()
    await engine.dispose()


async def test_repeated_result_write_is_idempotent(store):
    sub = submission("sub-00")
    await store.add_submission(sub)
    job, _ = await store.create_job(submission=sub, analyzer_id="length", config_hash=config_hash_for(ASSIGNMENT),
                                    idempotency_key="k", requested_by="s")
    await store.start(job.job_id)
    report = run_analyzer("length", sub, ASSIGNMENT)
    assert await store.complete(job.job_id, report) is True
    assert await store.complete(job.job_id, run_analyzer("length", sub, ASSIGNMENT)) is False
    assert len(await store.reports_for("sub-00")) == 1


async def test_commit_error_is_retried_without_duplicate(tmp_path):
    failures = [OperationalError("commit", {}, Exception("connection lost"))]

    def fail_once(job_id: str) -> None:
        if failures:
            raise failures.pop()

    engine, store = await make_store(tmp_path / "commit.sqlite3", before_commit=fail_once)
    service = await service_for(store, ScriptedAnalysis())
    job = await run_one(store, service)
    assert job.status == "succeeded"
    assert len(await store.reports_for("sub-00")) == 1
    assert [a["error_code"] for a in await store.attempts(job.job_id)] == ["db_unavailable", None]
    await service.stop()
    await engine.dispose()


async def test_structured_logs_have_fields_and_no_secrets(store, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    service = await service_for(store, ScriptedAnalysis([ConnectionError("token=secret-123")]))
    job = await run_one(store, service)
    await service.stop()
    lines = [JsonFormatter().format(r) for r in caplog.records if r.name == LOGGER_NAME]
    events = [json.loads(line) for line in lines]
    assert {"job_queued", "attempt_started", "attempt_failed", "job_succeeded"} <= {e["event"] for e in events}
    done = next(e for e in events if e["event"] == "job_succeeded")
    assert done["job_id"] == job.job_id and done["attempt_no"] == 2 and "duration_ms" in done
    assert done["correlation_id"] == job.correlation_id and done["analyzer_version"]
    text = "\n".join(lines)
    assert submission("sub-00").code.strip() not in text and "secret-123" not in text
