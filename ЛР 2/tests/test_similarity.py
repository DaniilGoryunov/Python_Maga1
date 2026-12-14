from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from school_backend.app import load_assignments
from school_backend.dto import parse_submission
from school_backend.experiment import check_no_family_leak, evaluate, iter_corpus, iter_jsonl, tune_threshold
from school_backend.models import Assignment
from school_backend.similarity import (
    InMemoryCatalog,
    SimilarityConfig,
    SimilarityService,
    extract_features,
)

from .conftest import RAW

LR2 = Path(__file__).resolve().parents[1] / "data" / "lr2"
TPL = "from typing import Iterable\n"
ASSIGNMENT = Assignment("assignment-01", TPL)
OTHER_ASSIGNMENT = Assignment("assignment-02", "")
SOLUTION = "def solve(values):\n    total = 0\n    for v in values:\n        total += v * v\n    return total\n"


def sub(sid: str, student: str, code: str, assignment: str = "assignment-01"):
    return parse_submission(dict(RAW, submission_id=sid, student_id=student, code=code,
                                 assignment_id=assignment))


def service(*subs, normalized=False, assignments=(ASSIGNMENT, OTHER_ASSIGNMENT)):
    return SimilarityService(InMemoryCatalog(subs, assignments), SimilarityConfig(normalize_identifiers=normalized))


def test_exact_copy_gets_max_score():
    s = service(sub("a", "st1", TPL + SOLUTION), sub("b", "st2", TPL + SOLUTION))
    r = s.compare_ids("a", "b")
    assert r.score == 1.0 and r.status == "ok"


def test_comments_and_formatting_do_not_change_tokens():
    reformatted = "# комментарий\n" + SOLUTION.replace("total = 0", "total=0  # счётчик") + "\n\n"
    s = service(sub("a", "st1", SOLUTION), sub("b", "st2", reformatted))
    assert s.compare_ids("a", "b").score == 1.0


def test_renamed_variables_raw_vs_normalized():
    renamed = SOLUTION.replace("total", "acc").replace("values", "xs").replace(" v", " item")
    subs = (sub("a", "st1", SOLUTION), sub("b", "st2", renamed))
    raw_score = service(*subs).compare_ids("a", "b").score
    norm_score = service(*subs, normalized=True).compare_ids("a", "b").score
    assert raw_score < 0.5
    assert norm_score == 1.0


def test_independent_solutions_score_low():
    other = "def solve(values):\n    return sum(x ** 2 for x in values)\n"
    s = service(sub("a", "st1", SOLUTION), sub("b", "st2", other))
    assert s.compare_ids("a", "b").score < 0.3


def test_template_only_is_explained_not_accused():
    only_tpl = TPL + "\ndef solve(values):\n    return 1\n"
    other = TPL + "\ndef solve(values):\n    return max(values)\n"
    s = service(sub("a", "st1", only_tpl), sub("b", "st2", other))
    r = s.compare_ids("a", "b")
    assert "шаблона исключены" in r.explanation
    assert "не доказательство" in r.explanation
    plain = SimilarityService(InMemoryCatalog([sub("a", "st1", only_tpl), sub("b", "st2", other)],
                                              [Assignment("assignment-01", "")]))
    assert plain.compare_ids("a", "b").score > r.score


def test_empty_features_give_insufficient_data():
    s = service(sub("a", "st1", TPL), sub("b", "st2", TPL))
    r = s.compare_ids("a", "b")
    assert r.score is None and r.status == "insufficient_data"


def test_syntax_error_is_handled():
    broken = 'def solve(:\n    return "unterminated\n'
    s = service(sub("a", "st1", SOLUTION), sub("b", "st2", broken))
    r = s.compare_ids("a", "b")
    assert r.score is None and r.status == "error"
    assert "tokenize_error" in r.explanation


def test_evidence_points_to_existing_lines():
    code_b = "x = 1\n" + SOLUTION
    s = service(sub("a", "st1", SOLUTION), sub("b", "st2", code_b))
    r = s.compare_ids("a", "b")
    for ranges, code in ((r.evidence_a, SOLUTION), (r.evidence_b, code_b)):
        lines = code.splitlines()
        assert ranges
        for start, end in ranges:
            assert 1 <= start <= end <= len(lines)
    assert r.evidence_b[0][0] == 2


def test_top_k_excludes_self_other_assignment_and_same_student():
    s = service(
        sub("q", "st1", SOLUTION),
        sub("copy", "st2", SOLUTION),
        sub("v2", "st1", SOLUTION + "\n"),
        sub("other", "st3", SOLUTION, "assignment-02"),
        sub("low", "st4", "def solve(values):\n    return 0\n"),
    )
    ids = [c.submission_id for c in s.top_k("q", k=10)]
    assert "q" not in ids and "other" not in ids and "v2" not in ids
    assert ids[0] == "copy"
    with_same = [c.submission_id for c in s.top_k("q", k=10, include_same_student=True)]
    assert "v2" in with_same


def test_index_keeps_all_positive_candidates_when_complete():
    subs = [sub(f"s{i}", f"st{i}", SOLUTION.replace("total", f"t{i % 3}")) for i in range(8)]
    s = service(*subs)
    index = s.build_index("assignment-01", max_df=1.0)
    for q in subs:
        full = {c.submission_id for c in s.top_k(q.submission_id, k=100)}
        fast = {c.submission_id for c in s.top_k(q.submission_id, k=100, index=index)}
        assert full == fast


def test_cache_key_includes_submission_hash_and_config():
    a = sub("a", "st1", SOLUTION)
    s = service(a, sub("b", "st2", SOLUTION))
    s.compare_ids("a", "b")
    s.compare_ids("a", "b")
    assert s.cache_hits == 2
    other_cfg = replace(s.config, n=4)
    assert other_cfg.config_hash(ASSIGNMENT) != s.config.config_hash(ASSIGNMENT)
    assert s.config.config_hash(ASSIGNMENT) != s.config.config_hash(Assignment("assignment-01", "import os\n"))


def test_features_are_lazy_pipeline():
    rows = iter_corpus(LR2 / "corpus.jsonl")
    meta, first = next(rows)
    assert meta["family_id"] == "F1" and first.submission_id == "lr2-f1-original"
    feats = extract_features(first, load_assignments(LR2 / "assignments.json")[0], SimilarityConfig())
    assert feats.template_ranges == ((1, 5),)


def test_corpus_size_and_no_family_leak():
    meta = {s.submission_id: m for m, s in iter_corpus(LR2 / "corpus.jsonl")}
    pairs = list(iter_jsonl(LR2 / "pairs.jsonl"))
    assert len(meta) >= 30 and len(pairs) >= 40
    assert sum(p["template_only"] for p in pairs) >= 5
    assert len({m_sid for m_sid in meta}) == len(meta)
    check_no_family_leak(meta)
    for p in pairs:
        assert meta[p["a"]]["split"] == meta[p["b"]]["split"] == p["split"]
    leaked = dict(meta)
    leaked["x"] = {"family_id": "F1", "split": "eval"}
    with pytest.raises(ValueError):
        check_no_family_leak(leaked)


def test_metrics_and_threshold():
    scores = [(0.9, True), (0.8, True), (0.2, False), (None, True), (0.6, False)]
    m = evaluate(scores, 0.7)
    assert (m.tp, m.fp, m.fn, m.tn, m.undetermined) == (2, 0, 0, 2, 1)
    assert m.precision == 1.0 and m.recall == 1.0 and m.undetermined_share == 0.2
    assert tune_threshold(scores) == 0.8
