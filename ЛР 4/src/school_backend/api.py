from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
from collections.abc import AsyncIterator
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import DBAPIError, OperationalError

from .auth import Principal, TokenAuth
from .db import Base, make_engine, make_sessionmaker
from .dto import parse_submission
from .errors import (
    Forbidden,
    IdempotencyConflict,
    InvalidTransition,
    NotFound,
    NotReady,
    QueueFull,
    SubmissionError,
)
from .jobs import AnalyzeFn, CrashHook, JobService, PoolAnalysis
from .models import Assignment
from .observability import configure_logging, log_event
from .settings import Settings
from .store import JobStore


class Unauthorized(Exception):
    pass


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    analyzer_id: str
    idempotency_key: str


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    outcome: str
    rationale: str = ""


def load_course(path: Path | str) -> list[tuple[Assignment, str]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return [(Assignment(i["assignment_id"], i["allowed_template"], tuple(i.get("requirements", ()))),
             i["teacher_id"]) for i in data]


def exit_at(point: str) -> CrashHook:
    async def hook(current: str, job_id: str) -> None:
        if current == point:
            log_event("simulated_crash", job_id=job_id, status=point)
            os._exit(70)

    return hook


async def start_service(service: JobService) -> None:
    try:
        await service.start()
    except Exception as exc:
        log_event("startup_failed", error_code=type(exc).__name__)
        raise


def get_service(request: Request) -> JobService:
    return request.app.state.service


def get_principal(request: Request, authorization: Annotated[str | None, Header()] = None) -> Principal:
    token = (authorization or "").removeprefix("Bearer ").strip()
    found = request.app.state.auth.principal(token) if token else None
    if found is None:
        raise Unauthorized
    return found


Svc = Annotated[JobService, Depends(get_service)]
User = Annotated[Principal, Depends(get_principal)]


def _error(status: int, code: str, message: str, field: str | None = None) -> JSONResponse:
    body = {"code": code, "message": message}
    if field is not None:
        body["field"] = field
    return JSONResponse(status_code=status, content={"error": body})


def create_app(settings: Settings, *, analyze: AnalyzeFn | None = None, auth: TokenAuth | None = None,
               crash: CrashHook | None = None) -> FastAPI:
    if auth is not None:
        token_auth = auth
    elif settings.auth_tokens_json:
        token_auth = TokenAuth.from_json(settings.auth_tokens_json)
    else:
        token_auth = TokenAuth.from_file(settings.auth_tokens_file)
    course = load_course(settings.assignments_file)
    if crash is None and settings.crash_point:
        crash = exit_at(settings.crash_point)
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings.database_url)
        if settings.create_schema:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        store = JobStore(make_sessionmaker(engine))
        await store.upsert_assignments(course)
        pool: Executor | None = None
        if analyze is None:
            workers = settings.executor.concurrency_limit
            pool = (ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"))
                    if settings.pool == "process" else ThreadPoolExecutor(workers))
        service = JobService(store, analyze if analyze is not None else PoolAnalysis(pool), settings.executor,
                             retry=settings.retry, crash=crash)
        app.state.store = store
        app.state.service = service
        startup = asyncio.create_task(start_service(service))
        try:
            yield
        finally:
            startup.cancel()
            await asyncio.gather(startup, return_exceptions=True)
            await service.stop()
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)
            await engine.dispose()

    app = FastAPI(title="School backend (ЛР 4)", lifespan=lifespan)
    app.state.auth = token_auth

    @app.exception_handler(Unauthorized)
    async def _unauthorized(_: Request, __: Unauthorized) -> JSONResponse:
        return _error(401, "unauthorized", "нужен действительный токен")

    @app.exception_handler(SubmissionError)
    async def _submission_error(_: Request, exc: SubmissionError) -> JSONResponse:
        return _error(409 if exc.code == "conflict" else 422, exc.code, exc.message, exc.field)

    @app.exception_handler(NotFound)
    async def _not_found(_: Request, __: NotFound) -> JSONResponse:
        return _error(404, "not_found", "объект не найден")

    @app.exception_handler(Forbidden)
    async def _forbidden(_: Request, exc: Forbidden) -> JSONResponse:
        return _error(403, "forbidden", str(exc))

    @app.exception_handler(IdempotencyConflict)
    async def _idem(_: Request, exc: IdempotencyConflict) -> JSONResponse:
        return _error(409, "idempotency_conflict", str(exc))

    @app.exception_handler(InvalidTransition)
    async def _transition(_: Request, exc: InvalidTransition) -> JSONResponse:
        return _error(409, "invalid_transition", str(exc))

    @app.exception_handler(QueueFull)
    async def _queue_full(_: Request, exc: QueueFull) -> JSONResponse:
        return _error(503, "queue_full", str(exc))

    @app.exception_handler(NotReady)
    async def _not_ready(_: Request, exc: NotReady) -> JSONResponse:
        return _error(503, "not_ready", str(exc))

    @app.exception_handler(DBAPIError)
    async def _db_down(_: Request, exc: DBAPIError) -> JSONResponse:
        if isinstance(exc, OperationalError):
            return _error(503, "db_unavailable", "база данных недоступна, повторите запрос позже")
        return _error(500, "db_error", "ошибка базы данных")

    @app.get("/health/live")
    async def live() -> dict:
        return {"status": "alive"}

    @app.get("/health/ready")
    async def ready(request: Request) -> JSONResponse:
        service: JobService | None = getattr(request.app.state, "service", None)
        if service is None or not service.ready:
            return JSONResponse(status_code=503, content={"status": "starting"})
        try:
            await request.app.state.store.ping()
        except (OperationalError, OSError):
            return JSONResponse(status_code=503, content={"status": "db_unavailable"})
        return JSONResponse(status_code=200, content={"status": "ready"})

    @app.post("/submissions")
    async def post_submission(payload: dict, user: User, svc: Svc) -> JSONResponse:
        sub = parse_submission(payload)
        status = await svc.submit(user, sub)
        return JSONResponse(status_code=201 if status == "accepted" else 200,
                            content={"status": status, "submission_id": sub.submission_id})

    @app.post("/submissions/{submission_id}/analysis")
    async def post_analysis(submission_id: str, body: AnalysisRequest, user: User, svc: Svc,
                            x_correlation_id: Annotated[str | None, Header()] = None) -> JSONResponse:
        job, created = await svc.enqueue(user, submission_id, body.analyzer_id, body.idempotency_key,
                                         x_correlation_id)
        return JSONResponse(status_code=202, content={**asdict(job), "created": created})

    @app.get("/jobs/{job_id}")
    async def get_job(job_id: str, user: User, svc: Svc) -> dict:
        return asdict(await svc.visible_job(user, job_id))

    @app.get("/jobs/{job_id}/attempts")
    async def get_attempts(job_id: str, user: User, svc: Svc) -> list[dict]:
        return await svc.attempts(user, job_id)

    @app.post("/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str, user: User, svc: Svc) -> dict:
        return asdict(await svc.cancel(user, job_id))

    @app.get("/submissions/{submission_id}/reports")
    async def get_reports(submission_id: str, user: User, svc: Svc) -> list[dict]:
        return await svc.reports(user, submission_id)

    @app.get("/submissions/{submission_id}/feedback")
    async def get_feedback(submission_id: str, user: User, svc: Svc) -> list[dict]:
        return await svc.feedback(user, submission_id)

    @app.post("/reports/{report_id}/decisions")
    async def post_decision(report_id: str, body: DecisionRequest, user: User, svc: Svc) -> JSONResponse:
        decision = await svc.decide(user, report_id, body.outcome, body.rationale)
        return JSONResponse(status_code=201, content=asdict(decision))

    @app.get("/reports/{report_id}/decisions")
    async def get_decisions(report_id: str, user: User, svc: Svc) -> list[dict]:
        return [asdict(d) for d in await svc.decisions(user, report_id)]

    @app.get("/diagnostics")
    async def diagnostics(user: User, svc: Svc) -> dict:
        return await svc.summary(user)

    return app


def app() -> FastAPI:
    return create_app(Settings.from_env())
