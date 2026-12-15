from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict
from datetime import datetime
from typing import Literal

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .db import AssignmentRow, JobRow, ReportRow, SubmissionRow, utcnow
from .errors import IdempotencyConflict, SubmissionError
from .hashing import submission_hash
from .models import AIDeclaration, AnalysisJob, AnalysisReport, Assignment, Submission

BeforeCommit = Callable[[str], None]


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _job(row: JobRow) -> AnalysisJob:
    return AnalysisJob(
        job_id=row.job_id, submission_id=row.submission_id, submission_hash=row.submission_hash,
        analyzer_id=row.analyzer_id, config_hash=row.config_hash, status=row.status,  # type: ignore[arg-type]
        attempt_no=row.attempt_no, idempotency_key=row.idempotency_key, error_code=row.error_code,
        error_message=row.error_message, created_at=row.created_at.isoformat(),
        started_at=_iso(row.started_at), finished_at=_iso(row.finished_at),
    )


def _submission(row: SubmissionRow) -> Submission:
    return Submission(
        schema_version=row.schema_version, submission_id=row.submission_id, student_id=row.student_id,
        assignment_id=row.assignment_id, submitted_at=row.submitted_at, text=row.text, code=row.code,
        template_id=row.template_id, ai_declaration=AIDeclaration(**row.ai_declaration),
    )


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
                         idempotency_key: str, requested_by: str) -> tuple[AnalysisJob, bool]:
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
        return await self._transition(job_id, from_statuses, status=status, error_code=error_code,
                                      error_message=message, finished_at=utcnow())

    async def complete(self, job_id: str, report: AnalysisReport) -> bool:
        async with self._sessions.begin() as s:
            result = await s.execute(update(JobRow).where(JobRow.job_id == job_id, JobRow.status == "running")
                                     .values(status="succeeded", finished_at=utcnow()))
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

    async def reports_for(self, submission_id: str) -> list[dict[str, object]]:
        async with self._sessions() as s:
            rows = (await s.execute(select(ReportRow).where(ReportRow.submission_id == submission_id)
                                    .order_by(ReportRow.created_at))).scalars()
            return [report_to_dict(r) for r in rows]

    async def recover(self) -> tuple[list[str], list[str]]:
        async with self._sessions() as s:
            queued = list((await s.execute(select(JobRow.job_id).where(JobRow.status == "queued")
                                           .order_by(JobRow.created_at))).scalars())
            running = list((await s.execute(select(JobRow.job_id).where(JobRow.status == "running"))).scalars())
        for job_id in running:
            await self.finish(job_id, "failed", "interrupted", "процесс остановлен во время выполнения")
        return queued, running
