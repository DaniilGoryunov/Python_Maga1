from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from school_backend.auth import Principal
from school_backend.errors import IdempotencyConflict, InvalidTransition, NotFound, QueueFull, SubmissionError
from school_backend.executor import ExecutorConfig
from school_backend.jobs import JobService, config_hash_for, run_analyzer

from .jobs_helpers import ASSIGNMENT, ControlledAnalysis, make_store, submission

STUDENT = Principal("student-01", "student")
TERMINAL = {"succeeded", "failed", "cancelled", "timed_out"}


@pytest.fixture
async def env(tmp_path):
    engine, store = await make_store(tmp_path / "jobs.sqlite3")
    yield store
    await engine.dispose()


async def no_sleep(_: float) -> None:
    pass


async def make_service(store, analysis, **cfg):
    service = JobService(store, analysis, ExecutorConfig(**cfg), sleep=no_sleep)
    await service.start()
    return service


async def add(store, sid):
    await store.add_submission(submission(sid))
    return sid


async def test_twenty_jobs_respect_limit_three(env):
    analysis = ControlledAnalysis(wait_for_release=True, reach=3)
    service = await make_service(env, analysis, concurrency_limit=3, queue_limit=20)
    jobs = []
    for i in range(20):
        sid = await add(env, f"sub-{i:02d}")
        job, _ = await service.enqueue(STUDENT, sid, "length", f"key-{i}")
        jobs.append(job.job_id)
    await asyncio.wait_for(analysis.reached.wait(), 5)
    assert analysis.active == 3
    analysis.release.set()
    await asyncio.wait_for(service.executor.drain(), 5)
    await service.stop()
    assert analysis.max_active == 3
    statuses = [(await env.get_job(j)).status for j in jobs]
    assert statuses == ["succeeded"] * 20


async def test_queue_overflow_is_explicit_and_submission_kept(env):
    analysis = ControlledAnalysis()
    analysis.modes["sub-00"] = "hang"
    service = await make_service(env, analysis, concurrency_limit=1, queue_limit=2)
    await service.enqueue(STUDENT, await add(env, "sub-00"), "length", "k0")
    await asyncio.wait_for(analysis.started.wait(), 5)
    await service.enqueue(STUDENT, await add(env, "sub-01"), "length", "k1")
    await service.enqueue(STUDENT, await add(env, "sub-02"), "length", "k2")
    sid = await add(env, "sub-03")
    with pytest.raises(QueueFull):
        await service.enqueue(STUDENT, sid, "length", "k3")
    assert await env.get_submission(sid) is not None
    assert await env.find_by_key("k3") is None
    await service.stop()


async def test_timeout_marks_job_timed_out(env):
    analysis = ControlledAnalysis()
    analysis.modes["sub-00"] = "hang"
    service = await make_service(env, analysis, timeout_s=0.2)
    job, _ = await service.enqueue(STUDENT, await add(env, "sub-00"), "length", "k0")
    await asyncio.wait_for(service.executor.drain(), 5)
    got = await env.get_job(job.job_id)
    assert (got.status, got.error_code) == ("timed_out", "timeout")
    await service.stop()


async def test_cancel_during_and_before_start(env):
    analysis = ControlledAnalysis()
    analysis.modes["sub-00"] = "hang"
    service = await make_service(env, analysis, concurrency_limit=1)
    running, _ = await service.enqueue(STUDENT, await add(env, "sub-00"), "length", "k0")
    waiting, _ = await service.enqueue(STUDENT, await add(env, "sub-01"), "length", "k1")
    await asyncio.wait_for(analysis.started.wait(), 5)

    assert (await service.cancel(STUDENT, waiting.job_id)).status == "cancelled"
    assert (await service.cancel(STUDENT, running.job_id)).status == "cancelled"
    await asyncio.wait_for(service.executor.drain(), 5)
    assert analysis.calls == 1
    assert analysis.active == 0
    with pytest.raises(InvalidTransition):
        await service.cancel(STUDENT, running.job_id)
    await service.stop()


async def test_cancel_with_stale_queued_status_stops_started_job(env):
    analysis = ControlledAnalysis()
    analysis.modes["sub-00"] = "hang"
    service = await make_service(env, analysis, concurrency_limit=1)
    job, _ = await service.enqueue(STUDENT, await add(env, "sub-00"), "length", "k0")
    await asyncio.wait_for(analysis.started.wait(), 5)
    stale = iter([replace(await env.get_job(job.job_id), status="queued")])
    visible_job = service.visible_job

    async def first_read_stale(principal, job_id):
        return next(stale, None) or await visible_job(principal, job_id)

    service.visible_job = first_read_stale
    assert (await service.cancel(STUDENT, job.job_id)).status == "cancelled"
    await asyncio.wait_for(service.executor.drain(), 5)
    assert analysis.active == 0
    assert (await env.get_job(job.job_id)).error_message == "отменено во время выполнения"
    await service.stop()


async def test_adapter_error_does_not_lose_other_results(env):
    analysis = ControlledAnalysis()
    analysis.modes["sub-01"] = "fail"
    service = await make_service(env, analysis)
    ids = [(await service.enqueue(STUDENT, await add(env, f"sub-{i:02d}"), "length", f"k{i}"))[0].job_id
           for i in range(3)]
    await asyncio.wait_for(service.executor.drain(), 5)
    jobs = [await env.get_job(j) for j in ids]
    assert [j.status for j in jobs] == ["succeeded", "failed", "succeeded"]
    assert jobs[1].error_code == "adapter_unavailable_retries_exhausted"
    await service.stop()


async def test_stop_leaves_no_unmanaged_tasks(env):
    analysis = ControlledAnalysis()
    analysis.modes["sub-00"] = "hang"
    service = await make_service(env, analysis)
    await service.enqueue(STUDENT, await add(env, "sub-00"), "length", "k0")
    await asyncio.wait_for(analysis.started.wait(), 5)
    await service.stop()
    assert service.executor.running == frozenset()
    assert not [t for t in asyncio.all_tasks() if t.get_name().startswith(("job-", "worker-")) and not t.done()]


async def test_idempotency_same_job_conflict_and_new_attempt(env):
    analysis = ControlledAnalysis()
    analysis.modes["sub-00"] = "fail"
    service = await make_service(env, analysis)
    sid = await add(env, "sub-00")
    first, created = await service.enqueue(STUDENT, sid, "length", "key")
    again, created_again = await service.enqueue(STUDENT, sid, "length", "key")
    assert created and not created_again and again.job_id == first.job_id
    with pytest.raises(IdempotencyConflict):
        await service.enqueue(STUDENT, sid, "template", "key")
    await asyncio.wait_for(service.executor.drain(), 5)
    assert (await env.get_job(first.job_id)).status == "failed"
    analysis.modes.clear()
    retry, _ = await service.enqueue(STUDENT, sid, "length", "key-retry")
    assert retry.attempt_no == 2 and retry.job_id != first.job_id
    await asyncio.wait_for(service.executor.drain(), 5)
    assert (await env.get_job(first.job_id)).status == "failed"
    assert (await env.get_job(retry.job_id)).status == "succeeded"
    await service.stop()


async def test_other_student_does_not_see_job(env):
    service = await make_service(env, ControlledAnalysis())
    job, _ = await service.enqueue(STUDENT, await add(env, "sub-00"), "length", "k0")
    with pytest.raises(NotFound):
        await service.visible_job(Principal("student-02", "student"), job.job_id)
    with pytest.raises(NotFound):
        await service.visible_job(Principal("teacher-02", "teacher"), job.job_id)
    assert await service.visible_job(Principal("teacher-01", "teacher"), job.job_id)
    await service.stop()


async def test_rollback_when_save_fails(tmp_path):
    def fail(job_id):
        raise RuntimeError("сбой записи")

    engine, store = await make_store(tmp_path / "rb.sqlite3", before_commit=fail)
    sub = submission("sub-00")
    await store.add_submission(sub)
    job, _ = await store.create_job(submission=sub, analyzer_id="length",
                                    config_hash=config_hash_for(ASSIGNMENT), idempotency_key="k", requested_by="s")
    await store.start(job.job_id)
    with pytest.raises(RuntimeError):
        await store.complete(job.job_id, run_analyzer("length", sub, ASSIGNMENT))
    assert (await store.get_job(job.job_id)).status == "running"
    assert await store.reports_for("sub-00") == []
    await engine.dispose()


async def test_restart_recovers_queued_and_running(tmp_path):
    path = tmp_path / "restart.sqlite3"
    engine, store = await make_store(path)
    sub = submission("sub-00")
    await store.add_submission(sub)
    await store.add_submission(submission("sub-01"))
    cfg = config_hash_for(ASSIGNMENT)
    queued, _ = await store.create_job(submission=sub, analyzer_id="length", config_hash=cfg,
                                       idempotency_key="q", requested_by="s")
    running, _ = await store.create_job(submission=submission("sub-01"), analyzer_id="length", config_hash=cfg,
                                        idempotency_key="r", requested_by="s")
    await store.start(running.job_id)
    await engine.dispose()

    engine, store = await make_store(path)
    service = await make_service(store, ControlledAnalysis())
    await asyncio.wait_for(service.executor.drain(), 5)
    assert (await store.get_job(queued.job_id)).status == "succeeded"
    assert (await store.get_job(running.job_id)).status == "succeeded"
    assert len(await store.reports_for("sub-00")) == 1
    assert len(await store.reports_for("sub-01")) == 1
    await service.stop()
    await engine.dispose()


def test_duplicate_and_conflict_in_db(tmp_path):
    async def scenario():
        engine, store = await make_store(tmp_path / "dup.sqlite3")
        sub = submission("sub-00")
        assert await store.add_submission(sub) == "accepted"
        assert await store.add_submission(sub) == "duplicate"
        with pytest.raises(SubmissionError):
            await store.add_submission(replace(sub, text="другое"))
        assert (await store.get_submission("sub-00")).text == sub.text
        await engine.dispose()

    asyncio.run(scenario())


async def test_worker_survives_status_write_failure(env):
    original_start, original_finish = env.start, env.finish

    async def is_bad(job_id):
        return (await env.get_job(job_id)).submission_id == "sub-bad"

    async def start(job_id):
        if await is_bad(job_id):
            raise OSError("БД недоступна")
        return await original_start(job_id)

    async def finish(job_id, *args, **kwargs):
        if await is_bad(job_id):
            raise OSError("БД недоступна")
        return await original_finish(job_id, *args, **kwargs)

    env.start, env.finish = start, finish
    service = await make_service(env, ControlledAnalysis(), concurrency_limit=1)
    await service.enqueue(STUDENT, await add(env, "sub-bad"), "length", "k-bad")
    good, _ = await service.enqueue(STUDENT, await add(env, "sub-ok"), "length", "k-ok")
    await asyncio.wait_for(service.executor.drain(), 5)
    assert (await env.get_job(good.job_id)).status == "succeeded"
    await service.stop()
