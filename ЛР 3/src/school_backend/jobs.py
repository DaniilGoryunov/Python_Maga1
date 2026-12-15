from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import Executor

from .analyzers import validate_report
from .app import AVAILABLE_ANALYZERS
from .auth import Principal
from .errors import AnalysisFailure, Forbidden, InvalidTransition, NotFound, SubmissionError
from .executor import ExecutorConfig, JobExecutor
from .hashing import stable_hash, submission_hash
from .models import TERMINAL_STATUSES, AnalysisContext, AnalysisJob, AnalysisReport, Assignment, Submission
from .store import JobStore

AnalyzeFn = Callable[[str, Submission, Assignment], Awaitable[AnalysisReport]]


def run_analyzer(analyzer_id: str, submission: Submission, assignment: Assignment) -> AnalysisReport:
    context = AnalysisContext(assignment)
    report = AVAILABLE_ANALYZERS[analyzer_id]().analyze(submission, context)
    return validate_report(report, submission, context)


class PoolAnalysis:
    def __init__(self, pool: Executor) -> None:
        self._pool = pool

    async def __call__(self, analyzer_id: str, submission: Submission, assignment: Assignment) -> AnalysisReport:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._pool, run_analyzer, analyzer_id, submission, assignment)


def config_hash_for(assignment: Assignment) -> str:
    return stable_hash(AnalysisContext(assignment).config_payload())


class JobService:
    def __init__(self, store: JobStore, analyze: AnalyzeFn, config: ExecutorConfig,
                 analyzers: Mapping[str, object] = AVAILABLE_ANALYZERS) -> None:
        self._store = store
        self._analyze = analyze
        self._analyzers = analyzers
        self.executor = JobExecutor(self.run_job, config, on_timeout=self._timed_out,
                                    on_cancelled=self._cancelled, on_error=self._crashed)

    async def start(self) -> None:
        queued, _interrupted = await self._store.recover()
        await self.executor.start()
        for job_id in queued:
            self.executor.submit(job_id, reserved=False)

    async def stop(self) -> None:
        await self.executor.stop()

    async def visible_submission(self, principal: Principal, submission_id: str) -> Submission:
        sub = await self._store.get_submission(submission_id)
        if sub is None:
            raise NotFound(submission_id)
        if principal.role == "student" and sub.student_id == principal.user_id:
            return sub
        if principal.role == "teacher":
            found = await self._store.get_assignment(sub.assignment_id)
            if found is not None and found[1] == principal.user_id:
                return sub
        raise NotFound(submission_id)

    async def visible_job(self, principal: Principal, job_id: str) -> AnalysisJob:
        job = await self._store.get_job(job_id)
        if job is None:
            raise NotFound(job_id)
        await self.visible_submission(principal, job.submission_id)
        return job

    async def submit(self, principal: Principal, sub: Submission) -> str:
        if principal.role != "student" or sub.student_id != principal.user_id:
            raise Forbidden("сдачу отправляет сам студент; student_id в теле должен совпадать с токеном")
        if await self._store.get_assignment(sub.assignment_id) is None:
            raise SubmissionError("schema_error", "assignment_id", "неизвестное задание")
        return await self._store.add_submission(sub)

    async def enqueue(self, principal: Principal, submission_id: str, analyzer_id: str,
                      idempotency_key: str) -> tuple[AnalysisJob, bool]:
        sub = await self.visible_submission(principal, submission_id)
        if analyzer_id not in self._analyzers:
            raise SubmissionError("schema_error", "analyzer_id", f"неизвестный анализатор: {analyzer_id}")
        if not idempotency_key.strip():
            raise SubmissionError("schema_error", "idempotency_key", "ожидается непустая строка")
        found = await self._store.get_assignment(sub.assignment_id)
        assert found is not None
        config_hash = config_hash_for(found[0])

        existing = await self._store.find_by_key(idempotency_key)
        if existing is not None:
            return JobStore.check_same_payload(existing, sub.submission_id, submission_hash(sub),
                                               analyzer_id, config_hash), False
        self.executor.reserve()
        try:
            job, created = await self._store.create_job(
                submission=sub, analyzer_id=analyzer_id, config_hash=config_hash,
                idempotency_key=idempotency_key, requested_by=principal.user_id)
        except BaseException:
            self.executor.release()
            raise
        if created:
            self.executor.submit(job.job_id)
        else:
            self.executor.release()
        return job, created

    async def cancel(self, principal: Principal, job_id: str) -> AnalysisJob:
        job = await self.visible_job(principal, job_id)
        if job.status in TERMINAL_STATUSES:
            raise InvalidTransition(f"задание уже завершено: {job.status}")
        if job.status == "queued" and await self._store.finish(job_id, "cancelled", "cancelled", "отменено до старта",
                                                               from_statuses=("queued",)):
            return await self.visible_job(principal, job_id)
        await self.executor.cancel_running(job_id)
        return await self.visible_job(principal, job_id)

    async def reports(self, principal: Principal, submission_id: str) -> list[dict[str, object]]:
        await self.visible_submission(principal, submission_id)
        return await self._store.reports_for(submission_id)

    async def run_job(self, job_id: str) -> None:
        job = await self._store.start(job_id)
        if job is None:
            return
        sub = await self._store.get_submission(job.submission_id)
        found = await self._store.get_assignment(sub.assignment_id) if sub else None
        if sub is None or found is None:
            await self._store.finish(job_id, "failed", "missing_data", "нет сдачи или задания")
            return
        try:
            report = await self._analyze(job.analyzer_id, sub, found[0])
        except AnalysisFailure as exc:
            await self._store.finish(job_id, "failed", "analyzer_error", str(exc))
            return
        except Exception as exc:
            await self._store.finish(job_id, "failed", "adapter_error", f"{type(exc).__name__}: {exc}")
            return
        await self._store.complete(job_id, report)

    async def _timed_out(self, job_id: str) -> None:
        await self._store.finish(job_id, "timed_out", "timeout", "превышен тайм-аут задания")

    async def _cancelled(self, job_id: str) -> None:
        await self._store.finish(job_id, "cancelled", "cancelled", "отменено во время выполнения")

    async def _crashed(self, job_id: str) -> None:
        await self._store.finish(job_id, "failed", "internal_error", "непредвиденный сбой обработчика")
