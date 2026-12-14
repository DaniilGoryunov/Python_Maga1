from __future__ import annotations

from collections.abc import Mapping

from .analyzers import AnalyzerRegistry, validate_report
from .errors import AnalysisFailure
from .models import AnalysisContext, AnalysisReport, Assignment
from .repositories import SubmissionRepository


class AnalysisService:
    def __init__(
        self,
        repository: SubmissionRepository,
        registry: AnalyzerRegistry,
        assignments: Mapping[str, Assignment],
    ) -> None:
        self._repository = repository
        self._registry = registry
        self._assignments = assignments

    def run(self, submission_id: str, analyzer_name: str) -> AnalysisReport:
        submission = self._repository.get(submission_id)
        if submission is None:
            raise AnalysisFailure("анализ возможен только после приёма сдачи")
        assignment = self._assignments.get(submission.assignment_id)
        if assignment is None:
            raise AnalysisFailure(f"неизвестное задание: {submission.assignment_id}")
        context = AnalysisContext(assignment)
        analyzer = self._registry.create(analyzer_name)
        try:
            report = analyzer.analyze(submission, context)
        except AnalysisFailure:
            raise
        except Exception as exc:
            raise AnalysisFailure(f"ошибка анализатора {analyzer_name}: {exc}") from exc
        return validate_report(report, submission, context)
