from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
import uuid


def call(base: str, method: str, path: str, token: str, body: object | None = None) -> tuple[int, object]:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(base + path, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def step(title: str, status: int, payload: object) -> None:
    print(f"\n== {title}: HTTP {status}")
    print(json.dumps(payload, ensure_ascii=False, indent=2)[:1500])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://localhost:8040")
    parser.add_argument("--student", required=True)
    parser.add_argument("--teacher", required=True)
    parser.add_argument("--submission-id", default=f"demo-{uuid.uuid4().hex[:8]}")
    args = parser.parse_args()
    sid = args.submission_id

    submission = {
        "schema_version": 1, "submission_id": sid, "student_id": "student-01", "assignment_id": "assignment-01",
        "submitted_at": "2026-12-14T12:00:00+03:00",
        "text": "Решение задачи о сумме.\n\nПроверено на примерах.",
        "code": "import sys\nfrom typing import Iterable\n\ndef solve(values: Iterable[int]) -> int:\n"
                "    return sum(values)\n",
        "template_id": "tpl-01",
        "ai_declaration": {"used": True, "tool": "GigaChat", "purpose": "Проверка формулировок отчёта",
                           "verified_by_student": True},
    }
    step("1. Студент отправляет работу", *call(args.base, "POST", "/submissions", args.student, submission))
    status, job = call(args.base, "POST", f"/submissions/{sid}/analysis", args.student,
                       {"analyzer_id": "template", "idempotency_key": f"{sid}-template"})
    step("2. Студент запускает анализ", status, job)
    for _ in range(50):
        status, job = call(args.base, "GET", f"/jobs/{job['job_id']}", args.student)
        if job["status"] not in ("queued", "running"):
            break
        time.sleep(0.2)
    step("3. Статус задания", status, job)
    status, reports = call(args.base, "GET", f"/submissions/{sid}/reports", args.teacher)
    step("4. Преподаватель читает основания", status, reports)
    report_id = reports[0]["report_id"]
    step("5. Преподаватель сохраняет решение", *call(
        args.base, "POST", f"/reports/{report_id}/decisions", args.teacher,
        {"outcome": "no_issue", "rationale": "Совпадение — разрешённый шаблон, ИИ заявлен"}))
    step("6. Студент получает обратную связь", *call(args.base, "GET", f"/submissions/{sid}/feedback", args.student))
    step("7. Сводка для преподавателя", *call(args.base, "GET", "/diagnostics", args.teacher))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
