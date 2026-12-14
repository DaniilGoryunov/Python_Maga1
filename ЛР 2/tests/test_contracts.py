from __future__ import annotations

import json
from dataclasses import replace

import pytest

from school_backend.analyzers import (
    AnalyzerRegistry,
    DeclarationAnalyzer,
    LengthAnalyzer,
    TemplateAnalyzer,
    template_ranges,
    validate_report,
)
from school_backend.app import AppConfig, build_application
from school_backend.dto import parse_submission
from school_backend.errors import AnalysisFailure, ConfigError
from school_backend.models import AnalysisContext
from school_backend.sources import InMemorySource, JSONLSource


def _sources(tmp_path, items):
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join(json.dumps(i, ensure_ascii=False) for i in items) + "\n", encoding="utf-8")
    return [InMemorySource(items), JSONLSource(path)]


def test_sources_share_contract(tmp_path, raw):
    items = [raw, dict(raw, submission_id="sub-002")]
    for source in _sources(tmp_path, items):
        with source.open() as records:
            loaded = list(records)
        assert [r.line_no for r in loaded] == [1, 2]
        assert [r.raw for r in loaded] == items
        assert all(r.error is None for r in loaded)


class _SpyOpener:
    def __init__(self):
        self.handle = None

    def __call__(self, *args, **kwargs):
        self.handle = open(*args, **kwargs)
        return self.handle


def test_file_closed_on_early_stop_and_on_error(tmp_path, raw):
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps(raw) + "\n" + json.dumps(raw) + "\n", encoding="utf-8")

    spy = _SpyOpener()
    with JSONLSource(path, opener=spy).open() as records:
        next(records)
    assert spy.handle.closed

    spy = _SpyOpener()
    with pytest.raises(RuntimeError):
        with JSONLSource(path, opener=spy).open() as records:
            for _ in records:
                raise RuntimeError("сбой обработки")
    assert spy.handle.closed


@pytest.mark.parametrize("analyzer", [LengthAnalyzer(), TemplateAnalyzer(), DeclarationAnalyzer()])
def test_analyzer_contract(analyzer, raw, assignment):
    sub = parse_submission(raw)
    ctx = AnalysisContext(assignment)
    first = validate_report(analyzer.analyze(sub, ctx), sub, ctx)
    second = validate_report(analyzer.analyze(sub, ctx), sub, ctx)
    assert first.analyzer_id == analyzer.analyzer_id and first.analyzer_version
    assert first.findings == second.findings
    assert first.report_id != second.report_id


def test_length_evidence_points_to_source_lines(raw, assignment):
    sub = parse_submission(raw)
    report = LengthAnalyzer().analyze(sub, AnalysisContext(assignment))
    finding = report.findings[0]
    assert finding.score is None and finding.kind == "rubric_feedback"
    text_lines = sub.text.splitlines()
    for ev in finding.evidence:
        source = (sub.text if ev.field == "text" else sub.code).splitlines()
        assert source[ev.start_line - 1].strip()
    assert [ev.start_line for ev in finding.evidence if ev.field == "text"] == [1, 3]
    assert len(text_lines) == 3


def test_template_found_and_marked_allowed(raw, assignment):
    sub = parse_submission(raw)
    report = TemplateAnalyzer().analyze(sub, AnalysisContext(assignment))
    finding = report.findings[0]
    assert finding.kind == "similarity"
    assert [(e.start_line, e.end_line) for e in finding.evidence] == [(1, 2)]
    assert "разрешённое" in finding.explanation
    assert template_ranges("a\nb\na\nb\n", "a\nb\n") == ((1, 2), (3, 4))
    assert template_ranges("a\n", "\n") == ()


def test_broken_analyzer_is_stopped_by_contract(raw, assignment):
    class Broken:
        analyzer_id = "broken"
        analyzer_version = "1.0"

        def analyze(self, submission, context):
            return replace(LengthAnalyzer().analyze(submission, context), submission_hash="bad")

    class Crashing:
        analyzer_id = "crashing"
        analyzer_version = "1.0"

        def analyze(self, submission, context):
            raise ZeroDivisionError

    factories = {"broken": Broken, "crashing": Crashing}
    app = build_application(AppConfig((assignment,), ("broken", "crashing")), factories=factories)
    app.intake.accept_payload(raw)
    with pytest.raises(AnalysisFailure, match="другую версию"):
        app.analysis.run("sub-001", "broken")
    with pytest.raises(AnalysisFailure, match="ошибка анализатора"):
        app.analysis.run("sub-001", "crashing")


def test_third_analyzer_without_changing_service(raw, assignment):
    app = build_application(AppConfig((assignment,), ("length", "template", "declaration")))
    raw["ai_declaration"] = {"used": True, "tool": "GigaChat", "purpose": "оформление", "verified_by_student": True}
    app.intake.accept_payload(raw)
    report = app.analysis.run("sub-001", "declaration")
    assert "GigaChat" in report.findings[0].explanation
    assert report.review_required is False


def test_bad_config_fails_before_first_request(assignment):
    with pytest.raises(ConfigError):
        build_application(AppConfig((assignment,), ("length", "no-such")))
    with pytest.raises(ConfigError):
        build_application(AppConfig((assignment, assignment), ("length",)))


def test_registry_rejects_unknown_and_duplicates():
    registry = AnalyzerRegistry()
    registry.register("length", LengthAnalyzer)
    with pytest.raises(ValueError):
        registry.register("length", LengthAnalyzer)
    with pytest.raises(AnalysisFailure):
        registry.create("nope")


def test_analysis_requires_accepted_submission(assignment):
    app = build_application(AppConfig((assignment,)))
    with pytest.raises(AnalysisFailure):
        app.analysis.run("missing", "length")
