from __future__ import annotations

import asyncio
import threading

from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine

from school_backend.api import create_app
from school_backend.db import make_sessionmaker
from school_backend.store import JobStore

from .conftest import RAW
from .test_api import AUTH, h, settings, started, submit_and_analyze, wait_job, wait_ready


def analyzed(client: TestClient) -> str:
    job = submit_and_analyze(client)
    wait_job(client, job["job_id"])
    return client.get("/submissions/sub-001/reports", headers=h("t-s1")).json()[0]["report_id"]


def test_end_to_end_decision_flow(tmp_path):
    with started(create_app(settings(tmp_path), auth=AUTH)) as c:
        report_id = analyzed(c)
        assert c.get(f"/reports/{report_id}/decisions", headers=h("t-t1")).json() == []

        r = c.post(f"/reports/{report_id}/decisions", json={"outcome": "needs_clarification",
                                                            "rationale": "Поясните цикл"}, headers=h("t-t1"))
        assert r.status_code == 201 and r.json()["teacher_id"] == "teacher-01"
        c.post(f"/reports/{report_id}/decisions", json={"outcome": "no_issue", "rationale": "Пояснение принято"},
               headers=h("t-t1"))
        history = c.get(f"/reports/{report_id}/decisions", headers=h("t-t1")).json()
        assert [d["outcome"] for d in history] == ["needs_clarification", "no_issue"]

        feedback = c.get("/submissions/sub-001/feedback", headers=h("t-s1")).json()
        assert feedback[0]["findings"] and [d["outcome"] for d in feedback[0]["decisions"]] == [
            "needs_clarification", "no_issue"]
        assert "teacher_id" not in feedback[0]["decisions"][0]


def test_decision_rules_and_access(tmp_path):
    with started(create_app(settings(tmp_path), auth=AUTH)) as c:
        report_id = analyzed(c)
        url = f"/reports/{report_id}/decisions"
        empty = c.post(url, json={"outcome": "policy_violation", "rationale": "  "}, headers=h("t-t1"))
        assert empty.status_code == 422 and empty.json()["error"]["field"] == "rationale"
        assert c.post(url, json={"outcome": "guilty"}, headers=h("t-t1")).status_code == 422
        assert c.post(url, json={"outcome": "no_issue"}, headers=h("t-s1")).status_code == 403
        assert c.post(url, json={"outcome": "no_issue"}, headers=h("t-t2")).status_code == 404
        assert c.post(url, json={"outcome": "no_issue"}, headers=h("t-s2")).status_code == 404
        assert c.get(url, headers=h("t-s2")).status_code == 404
        assert c.get("/submissions/sub-001/feedback", headers=h("t-s2")).status_code == 404
        assert c.get("/submissions/sub-001/reports", headers=h("t-s2")).status_code == 404


def test_correlation_attempts_and_diagnostics(tmp_path):
    with started(create_app(settings(tmp_path), auth=AUTH)) as c:
        assert c.post("/submissions", json=RAW, headers=h("t-s1")).status_code == 201
        job = c.post("/submissions/sub-001/analysis", json={"analyzer_id": "length", "idempotency_key": "c1"},
                     headers={**h("t-s1"), "X-Correlation-ID": "req-42"}).json()
        assert job["correlation_id"] == "req-42"
        wait_job(c, job["job_id"])
        assert c.get(f"/jobs/{job['job_id']}/attempts", headers=h("t-s1")).json()[0]["status"] == "succeeded"
        assert c.get("/diagnostics", headers=h("t-s1")).status_code == 403
        diag = c.get("/diagnostics", headers=h("t-t1")).json()
        assert diag["jobs_by_status"] == {"succeeded": 1} and diag["retries"] == 0


def test_liveness_vs_readiness_and_db_unavailable(tmp_path):
    with started(create_app(settings(tmp_path), auth=AUTH)) as c:
        assert c.get("/health/ready").status_code == 200
        assert c.post("/submissions", json=RAW, headers=h("t-s1")).status_code == 201

        c.app.state.service.ready = False
        assert c.get("/health/live").status_code == 200
        assert c.get("/health/ready").status_code == 503
        c.app.state.service.ready = True

        broken = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'no-such-dir' / 'x.sqlite3'}")
        store = c.app.state.store
        good = store._sessions
        store._sessions = make_sessionmaker(broken)
        try:
            assert c.get("/health/live").status_code == 200
            ready = c.get("/health/ready")
            assert ready.status_code == 503 and ready.json()["status"] == "db_unavailable"
            r = c.post("/submissions/sub-001/analysis", json={"analyzer_id": "length", "idempotency_key": "x"},
                       headers=h("t-s1"))
            assert r.status_code == 503 and r.json()["error"]["code"] == "db_unavailable"
        finally:
            store._sessions = good
            c.portal.call(broken.dispose)
        r = c.post("/submissions/sub-001/analysis", json={"analyzer_id": "length", "idempotency_key": "x"},
                   headers=h("t-s1"))
        assert r.status_code == 202


def test_not_ready_until_recovery_finishes(tmp_path, monkeypatch):
    gate = threading.Event()
    recover = JobStore.recover

    async def slow_recover(self):
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return await recover(self)

    monkeypatch.setattr(JobStore, "recover", slow_recover)
    with TestClient(create_app(settings(tmp_path), auth=AUTH)) as c:
        assert c.get("/health/live").status_code == 200
        ready = c.get("/health/ready")
        assert ready.status_code == 503 and ready.json()["status"] == "starting"
        assert c.post("/submissions", json=RAW, headers=h("t-s1")).status_code == 201
        body = {"analyzer_id": "length", "idempotency_key": "k1"}
        r = c.post("/submissions/sub-001/analysis", json=body, headers=h("t-s1"))
        assert r.status_code == 503 and r.json()["error"]["code"] == "not_ready"
        gate.set()
        wait_ready(c)
        assert c.post("/submissions/sub-001/analysis", json=body, headers=h("t-s1")).status_code == 202


def test_analyzer_never_creates_decisions(tmp_path):
    with started(create_app(settings(tmp_path), auth=AUTH)) as c:
        analyzed(c)
        assert c.portal.call(c.app.state.store.count_decisions) == 0
