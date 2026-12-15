from __future__ import annotations

import statistics
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict
from datetime import datetime
from typing import Literal

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .db import AssignmentRow, AttemptRow, DecisionRow, JobRow, ReportRow, SubmissionRow, utcnow
from .errors import IdempotencyConflict, SubmissionError
from .hashing import submission_hash
from .models import AIDeclaration, AnalysisJob, AnalysisReport, Assignment, Submission, TeacherDecision

BeforeCommit = Callable[[str], None]


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _job(row: JobRow) -> AnalysisJob:
    return AnalysisJob(
        job_id=row.job_id, submission_id=row.submission_id, submission_hash=row.submission_hash,
        analyzer_id=row.analyzer_id, config_hash=row.config_hash, status=row.status,  # type: ignore[arg-type]
        attempt_no=row.attempt_no, idempotency_key=row.idempotency_key, error_code=row.error_code,
        error_message=row.error_message, created_at=row.created_at.isoformat(),
        started_at=_iso(row.started_at), finished_at=_iso(row.finished_at), correlation_id=row.correlation_id,
    )


def _submission(row: SubmissionRow) -> Submission:
    return Submission(
        schema_version=row.schema_version, submission_id=row.submission_id, student_id=row.student_id,
        assignment_id=row.assignment_id, submitted_at=row.submitted_at, text=row.text, code=row.code,
        template_id=row.template_id, ai_declaration=AIDeclaration(**row.ai_declaration),
    )


def _decision(row: DecisionRow) -> TeacherDecision:
    return TeacherDecision(row.decision_id, row.report_id, row.teacher_id, row.outcome,  # type: ignore[arg-type]
                           row.rationale, row.created_at.isoformat())


def report_to_dict(row: ReportRow) -> dict[str, object]:
    return {
        "report_id": row.report_id, "job_id": row.job_id, "submission_id": row.submission_id,
        "submission_hash": row.submission_hash, "analyzer_id": row.analyzer_id,
        "analyzer_version": row.analyzer_version, "config_hash": row.config_hash,
        "findings": row.findings, "review_required": row.review_required, "created_at": row.created_at,
    }


class JobStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], *, before_commit: BeforeCommit | None = None):
        self._sessions = sessions
        self._before_commit = before_commit

    async def ping(self) -> None:
        async with self._sessions() as s:
            await s.execute(text("SELECT 1"))

    async def upsert_assignments(self, items: Iterable[tuple[Assignment, str]]) -> None:
        async with self._sessions.begin() as s:
            for assignment, teacher_id in items:
                await s.merge(AssignmentRow(
                    assignment_id=assignment.assignment_id, teacher_id=teacher_id,
                    allowed_template=assignment.allowed_template, requirements=list(assignment.requirements),
                ))

    async def get_assignment(self, assignment_id: str) -> tuple[Assignment, str] | None:
        async with self._sessions() as s:
            row = await s.get(AssignmentRow, assignment_id)
            if row is None:
                return None
            return Assignment(row.assignment_id, row.allowed_template, tuple(row.requirements)), row.teacher_id

    async def add_submission(self, sub: Submission) -> Literal["accepted", "duplicate"]:
        digest = submission_hash(sub)
        async with self._sessions.begin() as s:
            existing = await s.get(SubmissionRow, sub.submission_id)
            if existing is None:
                data = asdict(sub)
                data["ai_declaration"] = asdict(sub.ai_declaration)
                s.add(SubmissionRow(**data, submission_hash=digest))
                return "accepted"
        if existing.submission_hash == digest:
            return "duplicate"
        raise SubmissionError("conflict", "submission_id",
                              "сдача с этим id уже принята с другим содержимым")

    async def get_submission(self, submission_id: str) -> Submission | None:
        async with self._sessions() as s:
            row = await s.get(SubmissionRow, submission_id)
            return None if row is None else _submission(row)

    async def find_by_key(self, key: str) -> AnalysisJob | None:
        async with self._sessions() as s:
            row = (await s.execute(select(JobRow).where(JobRow.idempotency_key == key))).scalar_one_or_none()
            return None if row is None else _job(row)

    @staticmethod
    def check_same_payload(job: AnalysisJob, submission_id: str, digest: str, analyzer_id: str,
                           config_hash: str) -> AnalysisJob:
        if (job.submission_id, job.submission_hash, job.analyzer_id, job.config_hash) != (
                submission_id, digest, analyzer_id, config_hash):
            raise IdempotencyConflict("idempotency_key уже использован с другой нагрузкой")
        return job

    async def create_job(self, *, submission: Submission, analyzer_id: str, config_hash: str,
                         idempotency_key: str, requested_by: str,
                         correlation_id: str | None = None) -> tuple[AnalysisJob, bool]:
        digest = submission_hash(submission)
        try:
            async with self._sessions.begin() as s:
                row = (await s.execute(
                    select(JobRow).where(JobRow.idempotency_key == idempotency_key))).scalar_one_or_none()
                if row is not None:
                    return self.check_same_payload(_job(row), submission.submission_id, digest,
                                                   analyzer_id, config_hash), False
                previous = (await s.execute(select(func.count()).select_from(JobRow).where(
                    JobRow.submission_id == submission.submission_id, JobRow.analyzer_id == analyzer_id,
                    JobRow.config_hash == config_hash))).scalar_one()
                row = JobRow(
                    job_id=str(uuid.uuid4()), submission_id=submission.submission_id, submission_hash=digest,
                    analyzer_id=analyzer_id, config_hash=config_hash, idempotency_key=idempotency_key,
                    requested_by=requested_by, status="queued", attempt_no=previous + 1, created_at=utcnow(),
                    correlation_id=correlation_id,
                )
                s.add(row)
                await s.flush()
                return _job(row), True
        except IntegrityError:
            job = await self.find_by_key(idempotency_key)
            if job is None:
                raise
            return self.check_same_payload(job, submission.submission_id, digest, analyzer_id, config_hash), False

    async def get_job(self, job_id: str) -> AnalysisJob | None:
        async with self._sessions() as s:
            row = await s.get(JobRow, job_id)
            return None if row is None else _job(row)

    async def _transition(self, job_id: str, from_statuses: tuple[str, ...], **values: object) -> bool:
        async with self._sessions.begin() as s:
            result = await s.execute(
                update(JobRow).where(JobRow.job_id == job_id, JobRow.status.in_(from_statuses)).values(**values))
            return result.rowcount == 1

    async def start(self, job_id: str) -> AnalysisJob | None:
        if not await self._transition(job_id, ("queued",), status="running", started_at=utcnow()):
            return None
        return await self.get_job(job_id)

    async def finish(self, job_id: str, status: str, error_code: str | None = None,
                     message: str | None = None, *, from_statuses: tuple[str, ...] = ("queued", "running")) -> bool:
        async with self._sessions.begin() as s:
            result = await s.execute(
                update(JobRow).where(JobRow.job_id == job_id, JobRow.status.in_(from_statuses))
                .values(status=status, error_code=error_code, error_message=message, finished_at=utcnow()))
            if result.rowcount != 1:
                return False
            await s.execute(update(AttemptRow).where(AttemptRow.job_id == job_id, AttemptRow.finished_at.is_(None))
                            .values(status=status, error_code=error_code, finished_at=utcnow()))
            return True

    async def complete(self, job_id: str, report: AnalysisReport) -> bool:
        async with self._sessions.begin() as s:
            result = await s.execute(update(JobRow).where(JobRow.job_id == job_id, JobRow.status == "running")
                                     .values(status="succeeded", finished_at=utcnow(),
                                             error_code=None, error_message=None))
            if result.rowcount != 1:
                return False
            s.add(ReportRow(
                report_id=report.report_id, job_id=job_id, submission_id=report.submission_id,
                submission_hash=report.submission_hash, analyzer_id=report.analyzer_id,
                analyzer_version=report.analyzer_version, config_hash=report.config_hash,
                findings=[asdict(f) for f in report.findings], review_required=report.review_required,
                created_at=report.created_at,
            ))
            await s.flush()
            if self._before_commit is not None:
                self._before_commit(job_id)
        return True

    async def begin_attempt(self, job_id: str) -> int:
        async with self._sessions.begin() as s:
            number = (await s.execute(select(func.count()).select_from(AttemptRow)
                                      .where(AttemptRow.job_id == job_id))).scalar_one() + 1
            s.add(AttemptRow(job_id=job_id, attempt_no=number, status="running", started_at=utcnow()))
            return number

    async def finish_attempt(self, job_id: str, attempt_no: int, status: str, error_code: str | None,
                             duration_ms: int) -> None:
        async with self._sessions.begin() as s:
            await s.execute(update(AttemptRow).where(AttemptRow.job_id == job_id,
                                                     AttemptRow.attempt_no == attempt_no)
                            .values(status=status, error_code=error_code, duration_ms=duration_ms,
                                    finished_at=utcnow()))

    async def attempts(self, job_id: str) -> list[dict[str, object]]:
        async with self._sessions() as s:
            rows = (await s.execute(select(AttemptRow).where(AttemptRow.job_id == job_id)
                                    .order_by(AttemptRow.attempt_no))).scalars()
            return [{"attempt_no": r.attempt_no, "status": r.status, "error_code": r.error_code,
                     "duration_ms": r.duration_ms} for r in rows]

    async def recover(self) -> tuple[list[str], list[dict[str, str]]]:
        actions: list[dict[str, str]] = []
        async with self._sessions.begin() as s:
            open_attempts = (await s.execute(
                select(AttemptRow, JobRow.status).join(JobRow, JobRow.job_id == AttemptRow.job_id)
                .where(AttemptRow.finished_at.is_(None)))).all()
            for attempt, job_status in open_attempts:
                attempt.finished_at = utcnow()
                if job_status == "succeeded":
                    attempt.status, attempt.error_code = "succeeded", "ack_recovered"
                    actions.append({"job_id": attempt.job_id, "action": "ack_recovered"})
                else:
                    attempt.status, attempt.error_code = "interrupted", "crash"
            running = list((await s.execute(select(JobRow).where(JobRow.status == "running"))).scalars())
            for job in running:
                job.status = "queued"
                actions.append({"job_id": job.job_id, "action": "requeued_after_crash"})
        async with self._sessions() as s:
            queued = list((await s.execute(select(JobRow.job_id).where(JobRow.status == "queued")
                                           .order_by(JobRow.created_at))).scalars())
        return queued, actions

    async def reports_for(self, submission_id: str) -> list[dict[str, object]]:
        async with self._sessions() as s:
            rows = (await s.execute(select(ReportRow).where(ReportRow.submission_id == submission_id)
                                    .order_by(ReportRow.created_at))).scalars()
            return [report_to_dict(r) for r in rows]

    async def get_report(self, report_id: str) -> dict[str, object] | None:
        async with self._sessions() as s:
            row = await s.get(ReportRow, report_id)
            return None if row is None else report_to_dict(row)

    async def add_decision(self, report_id: str, teacher_id: str, outcome: str, rationale: str) -> TeacherDecision:
        async with self._sessions.begin() as s:
            row = DecisionRow(decision_id=str(uuid.uuid4()), report_id=report_id, teacher_id=teacher_id,
                              outcome=outcome, rationale=rationale, created_at=utcnow())
            s.add(row)
            await s.flush()
            return _decision(row)

    async def decisions_for(self, report_id: str) -> list[TeacherDecision]:
        async with self._sessions() as s:
            rows = (await s.execute(select(DecisionRow).where(DecisionRow.report_id == report_id)
                                    .order_by(DecisionRow.created_at))).scalars()
            return [_decision(r) for r in rows]

    async def count_decisions(self) -> int:
        async with self._sessions() as s:
            return (await s.execute(select(func.count()).select_from(DecisionRow))).scalar_one()

    async def summary(self) -> dict[str, object]:
        async with self._sessions() as s:
            by_status = dict((await s.execute(select(JobRow.status, func.count()).group_by(JobRow.status))).all())
            attempts = (await s.execute(select(func.count()).select_from(AttemptRow))).scalar_one()
            jobs_with_attempts = (await s.execute(
                select(func.count(func.distinct(AttemptRow.job_id))))).scalar_one()
            durations = list((await s.execute(select(AttemptRow.duration_ms).where(
                AttemptRow.status == "succeeded", AttemptRow.duration_ms.is_not(None)))).scalars())
            errors = dict((await s.execute(select(AttemptRow.error_code, func.count())
                                           .where(AttemptRow.error_code.is_not(None))
                                           .group_by(AttemptRow.error_code))).all())
        return {
            "jobs_by_status": by_status,
            "attempts": attempts,
            "retries": attempts - jobs_with_attempts,
            "attempt_errors": errors,
            "duration_ms": {"median": statistics.median(durations) if durations else None,
                            "max": max(durations) if durations else None, "count": len(durations)},
        }
