from __future__ import annotations

import math
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from .errors import AnalysisFailure
from .hashing import stable_hash, submission_hash
from .models import AnalysisContext, AnalysisReport, Evidence, Finding, Submission


class Analyzer(Protocol):
    analyzer_id: str
    analyzer_version: str

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport: ...


def make_report(
    submission: Submission,
    context: AnalysisContext,
    analyzer: Analyzer,
    findings: tuple[Finding, ...],
    *,
    review_required: bool = False,
) -> AnalysisReport:
    return AnalysisReport(
        report_id=str(uuid.uuid4()),
        submission_id=submission.submission_id,
        submission_hash=submission_hash(submission),
        analyzer_id=analyzer.analyzer_id,
        analyzer_version=analyzer.analyzer_version,
        config_hash=stable_hash(context.config_payload()),
        findings=findings,
        created_at=datetime.now(UTC).isoformat(),
        review_required=review_required,
    )


def nonempty_lines(text: str) -> tuple[int, ...]:
    return tuple(no for no, line in enumerate(text.splitlines(), 1) if line.strip())


class LengthAnalyzer:
    analyzer_id = "length"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        text_lines = nonempty_lines(submission.text)
        code_lines = nonempty_lines(submission.code)
        evidence = tuple(
            Evidence(submission.submission_id, name, no, no)
            for name, numbers in (("text", text_lines), ("code", code_lines))
            for no in numbers
        )
        finding = Finding(
            "rubric_feedback", None, evidence,
            f"Непустые строки: text={len(text_lines)}, code={len(code_lines)}. "
            "Длина не оценивает правильность решения.",
        )
        return make_report(submission, context, self, (finding,))


def template_ranges(code: str, template: str) -> tuple[tuple[int, int], ...]:
    template_lines = template.splitlines()
    if not any(line.strip() for line in template_lines):
        return ()
    code_lines = code.splitlines()
    width = len(template_lines)
    return tuple(
        (i + 1, i + width)
        for i in range(len(code_lines) - width + 1)
        if code_lines[i:i + width] == template_lines
    )


class TemplateAnalyzer:
    analyzer_id = "template"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        ranges = template_ranges(submission.code, context.assignment.allowed_template)
        evidence = tuple(Evidence(submission.submission_id, "code", a, b) for a, b in ranges)
        if ranges:
            explanation = (f"Найдено блоков разрешённого шаблона: {len(ranges)}. "
                           "Это разрешённое совпадение, а не основание для санкции.")
            score: float | None = 1.0
        else:
            explanation = "Точное совпадение с разрешённым шаблоном не найдено."
            score = 0.0
        return make_report(submission, context, self, (Finding("similarity", score, evidence, explanation),))


class DeclarationAnalyzer:
    analyzer_id = "declaration"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        d = submission.ai_declaration
        filled = bool(d.tool and d.tool.strip() and d.purpose and d.purpose.strip())
        if not d.used:
            explanation = "Использование ИИ не заявлено. Авторство автоматически не определялось."
        elif filled:
            explanation = f"ИИ заявлен: инструмент {d.tool}, цель: {d.purpose}."
        else:
            explanation = "ИИ заявлен, но декларация пустая."
        return make_report(
            submission, context, self, (Finding("rubric_feedback", None, (), explanation),),
            review_required=d.used and not filled,
        )


AnalyzerFactory = Callable[[], Analyzer]


class AnalyzerRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, AnalyzerFactory] = {}

    def register(self, name: str, factory: AnalyzerFactory) -> None:
        if not name.strip() or name in self._factories:
            raise ValueError(f"имя анализатора должно быть непустым и уникальным: {name!r}")
        self._factories[name] = factory

    def names(self) -> tuple[str, ...]:
        return tuple(self._factories)

    def create(self, name: str) -> Analyzer:
        try:
            analyzer = self._factories[name]()
        except KeyError as exc:
            raise AnalysisFailure(f"неизвестный анализатор: {name}") from exc
        if analyzer.analyzer_id != name:
            raise AnalysisFailure("имя регистрации не совпадает с analyzer_id")
        return analyzer


def validate_report(report: object, submission: Submission, context: AnalysisContext) -> AnalysisReport:
    if not isinstance(report, AnalysisReport):
        raise AnalysisFailure("анализатор вернул не AnalysisReport")
    if report.submission_id != submission.submission_id or report.submission_hash != submission_hash(submission):
        raise AnalysisFailure("отчёт ссылается на другую версию сдачи")
    if report.config_hash != stable_hash(context.config_payload()):
        raise AnalysisFailure("отчёт построен с другой конфигурацией")
    if not report.analyzer_id or not report.analyzer_version:
        raise AnalysisFailure("analyzer_id и analyzer_version обязательны")
    line_counts = {"text": len(submission.text.splitlines()), "code": len(submission.code.splitlines())}
    for finding in report.findings:
        if finding.score is not None and not (math.isfinite(finding.score) and 0 <= finding.score <= 1):
            raise AnalysisFailure("score вне диапазона [0, 1]")
        for ev in finding.evidence:
            if ev.submission_id != submission.submission_id:
                raise AnalysisFailure("evidence ссылается на другую сдачу")
            if not 1 <= ev.start_line <= ev.end_line <= line_counts.get(ev.field, 0):
                raise AnalysisFailure(f"evidence вне исходных строк: {ev}")
    return report
