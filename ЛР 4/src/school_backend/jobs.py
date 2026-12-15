from __future__ import annotations

import asyncio
import random
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import Executor

from .analyzers import validate_report
from .app import AVAILABLE_ANALYZERS
from .auth import Principal
from .errors import Forbidden, InvalidTransition, NotFound, NotReady, SubmissionError
from .executor import ExecutorConfig, JobExecutor
from .hashing import stable_hash, submission_hash
from .models import (
    TERMINAL_STATUSES,
    AnalysisContext,
    AnalysisJob,
    AnalysisReport,
    Assignment,
    Submission,
    TeacherDecision,
)
from .observability import log_event
from .retry import RetryPolicy, classify
from .store import JobStore

AnalyzeFn = Callable[[str, Submission, Assignment], Awaitable[AnalysisReport]]
CrashHook = Callable[[str, str], Awaitable[None]]
Sleep = Callable[[float], Awaitable[None]]
OUTCOMES = ("no_issue", "needs_clarification", "policy_violation")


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
    def __init__(self, store: JobStore, analyze: AnalyzeFn, config: ExecutorConfig, *,
                 retry: RetryPolicy | None = None, rng: random.Random | None = None,
                 sleep: Sleep = asyncio.sleep, crash: CrashHook | None = None,
                 analyzers: Mapping[str, object] = AVAILABLE_ANALYZERS) -> None:
        self._store = store
        self._analyze = analyze
        self._analyzers = analyzers
        self._retry = retry if retry is not None else RetryPolicy()
        self._rng = rng if rng is not None else random.Random()
        self._sleep = sleep
        self._crash = crash
        self.ready = False
        self.executor = JobExecutor(self.run_job, config, on_timeout=self._timed_out,
                                    on_cancelled=self._cancelled, on_error=self._crashed)

    async def start(self) -> None:
        queued, actions = await self._store.recover()
        for action in actions:
            log_event(action["action"], job_id=action["job_id"])
        await self.executor.start()
        for job_id in queued:
            self.executor.submit(job_id, reserved=False)
        self.ready = True

    async def stop(self) -> None:
        self.ready = False
        await self.executor.stop()

    async def visible_submission(self, principal: Principal, submission_id: str) -> Submission:
        sub = await self._store.get_submission(submission_id)
        if sub is None:
            raise NotFound(submission_id)
        if principal.role == "student" and sub.student_id == principal.user_id:
            return sub
        if principal.role == "teacher" and await self._is_teacher_of(principal, sub):
            return sub
        raise NotFound(submission_id)

    async def _is_teacher_of(self, principal: Principal, sub: Submission) -> bool:
        found = await self._store.get_assignment(sub.assignment_id)
        return found is not None and found[1] == principal.user_id

    async def visible_job(self, principal: Principal, job_id: str) -> AnalysisJob:
        job = await self._store.get_job(job_id)
        if job is None:
            raise NotFound(job_id)
        await self.visible_submission(principal, job.submission_id)
        return job

    async def visible_report(self, principal: Principal, report_id: str) -> tuple[dict[str, object], Submission]:
        report = await self._store.get_report(report_id)
        if report is None:
            raise NotFound(report_id)
        return report, await self.visible_submission(principal, str(report["submission_id"]))

    async def submit(self, principal: Principal, sub: Submission) -> str:
        if principal.role != "student" or sub.student_id != principal.user_id:
            raise Forbidden("сдачу отправляет сам студент; student_id в теле должен совпадать с токеном")
        if await self._store.get_assignment(sub.assignment_id) is None:
            raise SubmissionError("schema_error", "assignment_id", "неизвестное задание")
        return await self._store.add_submission(sub)

    async def enqueue(self, principal: Principal, submission_id: str, analyzer_id: str,
                      idempotency_key: str, correlation_id: str | None = None) -> tuple[AnalysisJob, bool]:
        if not self.ready:
            raise NotReady("сервис восстанавливает очередь, повторите запрос позже")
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
                idempotency_key=idempotency_key, requested_by=principal.user_id,
                correlation_id=correlation_id or str(uuid.uuid4()))
        except BaseException:
            self.executor.release()
            raise
        if created:
            log_event("job_queued", correlation_id=job.correlation_id, job_id=job.job_id, status="queued",
                      analyzer_id=analyzer_id)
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

    async def attempts(self, principal: Principal, job_id: str) -> list[dict[str, object]]:
        await self.visible_job(principal, job_id)
        return await self._store.attempts(job_id)

    async def summary(self, principal: Principal) -> dict[str, object]:
        if principal.role != "teacher":
            raise Forbidden("сводка доступна преподавателю")
        return await self._store.summary()

    async def decide(self, principal: Principal, report_id: str, outcome: str, rationale: str) -> TeacherDecision:
        _, sub = await self.visible_report(principal, report_id)
        if principal.role != "teacher" or not await self._is_teacher_of(principal, sub):
            raise Forbidden("решение принимает преподаватель этого задания")
        if outcome not in OUTCOMES:
            raise SubmissionError("schema_error", "outcome", f"допустимо: {', '.join(OUTCOMES)}")
        if outcome == "policy_violation" and not rationale.strip():
            raise SubmissionError("schema_error", "rationale", "для policy_violation нужно непустое обоснование")
        return await self._store.add_decision(report_id, principal.user_id, outcome, rationale)

    async def decisions(self, principal: Principal, report_id: str) -> list[TeacherDecision]:
        await self.visible_report(principal, report_id)
        return await self._store.decisions_for(report_id)

    async def feedback(self, principal: Principal, submission_id: str) -> list[dict[str, object]]:
        await self.visible_submission(principal, submission_id)
        result = []
        for report in await self._store.reports_for(submission_id):
            decisions = await self._store.decisions_for(str(report["report_id"]))
            result.append({
                "report_id": report["report_id"], "analyzer_id": report["analyzer_id"],
                "findings": [{"kind": f["kind"], "explanation": f["explanation"],
                              "lines": [[e["field"], e["start_line"], e["end_line"]] for e in f["evidence"]]}
                             for f in report["findings"]],  # type: ignore[union-attr]
                "decisions": [{"outcome": d.outcome, "rationale": d.rationale, "created_at": d.created_at}
                              for d in decisions],
            })
        return result

    async def run_job(self, job_id: str) -> None:
        job = await self._store.start(job_id)
        if job is None:
            return
        sub = await self._store.get_submission(job.submission_id)
        found = await self._store.get_assignment(sub.assignment_id) if sub else None
        if sub is None or found is None:
            await self._store.finish(job_id, "failed", "missing_data", "нет сдачи или задания")
            return
        base = {"correlation_id": job.correlation_id, "job_id": job_id, "analyzer_id": job.analyzer_id}
        while True:
            done = len(await self._store.attempts(job_id))
            if done >= self._retry.max_attempts:
                await self._store.finish(job_id, "failed", "retries_exhausted",
                                         f"исчерпано {self._retry.max_attempts} попыток")
                log_event("job_failed", **base, attempt_no=done, status="failed", error_code="retries_exhausted")
                return
            attempt_no = await self._store.begin_attempt(job_id)
            started = time.perf_counter()
            log_event("attempt_started", **base, attempt_no=attempt_no, status="running")
            try:
                report = await self._analyze(job.analyzer_id, sub, found[0])
                if self._crash:
                    await self._crash("after_compute", job_id)
                saved = await self._store.complete(job_id, report)
            except Exception as exc:
                info = classify(exc)
                duration = int((time.perf_counter() - started) * 1000)
                await self._store.finish_attempt(job_id, attempt_no, "failed", info.code, duration)
                log_event("attempt_failed", **base, attempt_no=attempt_no, status="failed",
                          duration_ms=duration, error_code=info.code)
                if info.transient and attempt_no < self._retry.max_attempts:
                    await self._sleep(self._retry.delay(attempt_no, self._rng))
                    continue
                code = info.code if not info.transient else f"{info.code}_retries_exhausted"
                await self._store.finish(job_id, "failed", code, f"{type(exc).__name__}: {exc}"[:500])
                log_event("job_failed", **base, attempt_no=attempt_no, status="failed", error_code=code)
                return
            if self._crash:
                await self._crash("after_save", job_id)
            duration = int((time.perf_counter() - started) * 1000)
            status = "succeeded" if saved else "discarded"
            await self._store.finish_attempt(job_id, attempt_no, status, None, duration)
            log_event("job_" + status, **base, attempt_no=attempt_no, status=status, duration_ms=duration,
                      analyzer_version=report.analyzer_version)
            return

    async def _timed_out(self, job_id: str) -> None:
        await self._store.finish(job_id, "timed_out", "timeout", "превышен тайм-аут задания")
        log_event("job_timed_out", job_id=job_id, status="timed_out", error_code="timeout")

    async def _cancelled(self, job_id: str) -> None:
        await self._store.finish(job_id, "cancelled", "cancelled", "отменено во время выполнения")
        log_event("job_cancelled", job_id=job_id, status="cancelled")

    async def _crashed(self, job_id: str) -> None:
        await self._store.finish(job_id, "failed", "internal_error", "непредвиденный сбой обработчика")
        log_event("job_failed", job_id=job_id, status="failed", error_code="internal_error")
