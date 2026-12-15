from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from school_backend.api import create_app
from school_backend.auth import Principal, TokenAuth
from school_backend.settings import Settings

from .conftest import RAW

CONFIG = Path(__file__).resolve().parents[1] / "config"
AUTH = TokenAuth({
    "t-s1": Principal("student-01", "student"),
    "t-s2": Principal("student-02", "student"),
    "t-t1": Principal("teacher-01", "teacher"),
    "t-t2": Principal("teacher-02", "teacher"),
})


def h(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def settings(tmp_path) -> Settings:
    return Settings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'api.sqlite3'}",
                    assignments_file=str(CONFIG / "assignments.json"))


def wait_ready(client: TestClient) -> None:
    deadline = time.monotonic() + 5
    while client.get("/health/ready").status_code != 200:
        if time.monotonic() > deadline:
            raise AssertionError("сервис не стал готов")
        time.sleep(0.02)


@contextmanager
def started(app) -> Iterator[TestClient]:
    with TestClient(app) as c:
        wait_ready(c)
        yield c


@pytest.fixture
def client(tmp_path):
    with started(create_app(settings(tmp_path), auth=AUTH)) as c:
        yield c


def wait_job(client: TestClient, job_id: str, token: str = "t-s1") -> dict:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = client.get(f"/jobs/{job_id}", headers=h(token)).json()
        if job["status"] in ("succeeded", "failed", "cancelled", "timed_out"):
            return job
        time.sleep(0.02)
    raise AssertionError("задание не завершилось")


def submit_and_analyze(client: TestClient, key: str = "k1") -> dict:
    assert client.post("/submissions", json=RAW, headers=h("t-s1")).status_code == 201
    r = client.post("/submissions/sub-001/analysis", json={"analyzer_id": "length", "idempotency_key": key},
                    headers=h("t-s1"))
    assert r.status_code == 202
    return r.json()


def test_submission_statuses(client):
    assert client.post("/submissions", json=RAW).status_code == 401
    assert client.post("/submissions", json=RAW, headers=h("bad")).status_code == 401
    assert client.post("/submissions", json=RAW, headers=h("t-s1")).status_code == 201
    assert client.post("/submissions", json=RAW, headers=h("t-s1")).json()["status"] == "duplicate"
    r = client.post("/submissions", json=dict(RAW, text="другое"), headers=h("t-s1"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    assert client.post("/submissions", json=dict(RAW, submission_id="x"), headers=h("t-s2")).status_code == 403
    bad = client.post("/submissions", json=dict(RAW, submission_id="y", studnet_id="1"), headers=h("t-s1"))
    assert bad.status_code == 422 and bad.json()["error"]["field"] == "studnet_id"


def test_analysis_flow_and_reports(client):
    job = submit_and_analyze(client)
    assert job["status"] in ("queued", "running", "succeeded")
    done = wait_job(client, job["job_id"])
    assert done["status"] == "succeeded"
    reports = client.get("/submissions/sub-001/reports", headers=h("t-s1")).json()
    assert len(reports) == 1 and reports[0]["job_id"] == job["job_id"]
    assert client.post(f"/jobs/{job['job_id']}/cancel", headers=h("t-s1")).status_code == 409


def test_idempotency_over_http(client):
    job = submit_and_analyze(client, "same")
    again = client.post("/submissions/sub-001/analysis", json={"analyzer_id": "length", "idempotency_key": "same"},
                        headers=h("t-s1"))
    assert again.status_code == 202 and again.json()["job_id"] == job["job_id"]
    other = client.post("/submissions/sub-001/analysis", json={"analyzer_id": "template", "idempotency_key": "same"},
                        headers=h("t-s1"))
    assert other.status_code == 409


def test_access_rules(client):
    job = submit_and_analyze(client)
    wait_job(client, job["job_id"])
    for token in ("t-s2", "t-t2"):
        assert client.get(f"/jobs/{job['job_id']}", headers=h(token)).status_code == 404
        assert client.get("/submissions/sub-001/reports", headers=h(token)).status_code == 404
        assert client.post(f"/jobs/{job['job_id']}/cancel", headers=h(token)).status_code == 404
    assert client.get("/jobs/no-such-job", headers=h("t-s2")).json() == \
        client.get(f"/jobs/{job['job_id']}", headers=h("t-s2")).json()
    assert client.get("/submissions/sub-001/reports", headers=h("t-t1")).status_code == 200
    assert client.get(f"/jobs/{job['job_id']}", headers=h("t-s1")).status_code == 200


def test_reports_survive_restart(tmp_path):
    with started(create_app(settings(tmp_path), auth=AUTH)) as c:
        job = submit_and_analyze(c)
        wait_job(c, job["job_id"])
    with started(create_app(settings(tmp_path), auth=AUTH)) as c:
        reports = c.get("/submissions/sub-001/reports", headers=h("t-s1")).json()
        assert [r["job_id"] for r in reports] == [job["job_id"]]
        assert c.get(f"/jobs/{job['job_id']}", headers=h("t-s1")).json()["status"] == "succeeded"
