from __future__ import annotations

import builtins
import io
import keyword
import tokenize
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol

from .analyzers import template_ranges
from .hashing import stable_hash, submission_hash
from .models import Assignment, Submission

Gram = tuple[str, ...]

_SKIP = {tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT,
         tokenize.ENDMARKER, tokenize.ENCODING}
_KEEP_NAMES = frozenset(keyword.kwlist) | frozenset(dir(builtins))


@dataclass(frozen=True, slots=True)
class SimilarityConfig:
    n: int = 3
    normalize_identifiers: bool = False
    version: str = "lr2-1"

    @property
    def method(self) -> str:
        return "normalized" if self.normalize_identifiers else "raw"

    def config_hash(self, assignment: Assignment) -> str:
        return stable_hash({
            "n": self.n, "normalize": self.normalize_identifiers, "version": self.version,
            "template": assignment.allowed_template,
        })


@dataclass(frozen=True, slots=True)
class CodeFeatures:
    submission_id: str
    student_id: str
    assignment_id: str
    grams: frozenset[Gram]
    gram_lines: Mapping[Gram, tuple[int, int]]
    template_ranges: tuple[tuple[int, int], ...]
    template_tokens: int
    error: str | None = None


def _token_values(code: str, template_lines: set[int], config: SimilarityConfig) -> tuple[list[tuple[str, int]], int]:
    values: list[tuple[str, int]] = []
    skipped = 0
    for tok in tokenize.generate_tokens(io.StringIO(code).readline):
        if tok.type in _SKIP:
            continue
        if tok.start[0] in template_lines:
            skipped += 1
            continue
        value = tok.string
        if config.normalize_identifiers:
            if tok.type == tokenize.NAME and value not in _KEEP_NAMES:
                value = "ID"
            elif tok.type == tokenize.STRING:
                value = "STR"
        values.append((value, tok.start[0]))
    return values, skipped


def extract_features(submission: Submission, assignment: Assignment, config: SimilarityConfig) -> CodeFeatures:
    ranges = template_ranges(submission.code, assignment.allowed_template)
    template_lines = {no for a, b in ranges for no in range(a, b + 1)}
    base = dict(submission_id=submission.submission_id, student_id=submission.student_id,
                assignment_id=submission.assignment_id, template_ranges=ranges)
    try:
        tokens, skipped = _token_values(submission.code, template_lines, config)
    except (tokenize.TokenError, SyntaxError) as exc:
        return CodeFeatures(grams=frozenset(), gram_lines={}, template_tokens=0,
                            error=f"tokenize_error: {exc}", **base)
    gram_lines: dict[Gram, tuple[int, int]] = {}
    for i in range(len(tokens) - config.n + 1):
        window = tokens[i:i + config.n]
        gram_lines.setdefault(tuple(v for v, _ in window), (window[0][1], window[-1][1]))
    return CodeFeatures(grams=frozenset(gram_lines), gram_lines=gram_lines, template_tokens=skipped, **base)


def _merge(lines: Iterable[tuple[int, int]], limit: int = 5) -> tuple[tuple[int, int], ...]:
    merged: list[list[int]] = []
    for a, b in sorted(lines):
        if merged and a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return tuple((a, b) for a, b in merged[:limit])


@dataclass(frozen=True, slots=True)
class PairResult:
    a: str
    b: str
    score: float | None
    status: Literal["ok", "insufficient_data", "error"]
    shared: int
    union: int
    evidence_a: tuple[tuple[int, int], ...]
    evidence_b: tuple[tuple[int, int], ...]
    explanation: str


def compare(fa: CodeFeatures, fb: CodeFeatures) -> PairResult:
    template_note = ""
    if fa.template_ranges or fb.template_ranges:
        template_note = (" Строки разрешённого шаблона исключены из сравнения "
                         f"(a: {list(fa.template_ranges)}, b: {list(fb.template_ranges)}).")
    if fa.error or fb.error:
        reason = fa.error or fb.error
        return PairResult(fa.submission_id, fb.submission_id, None, "error", 0, 0, (), (),
                          f"Код не разобран токенизатором, score не вычислен: {reason}.")
    shared = fa.grams & fb.grams
    union = len(fa.grams | fb.grams)
    if union == 0:
        return PairResult(fa.submission_id, fb.submission_id, None, "insufficient_data", 0, 0, (), (),
                          "Нет признаков вне шаблона — недостаточно данных." + template_note)
    score = len(shared) / union
    return PairResult(
        fa.submission_id, fb.submission_id, score, "ok", len(shared), union,
        _merge(fa.gram_lines[g] for g in shared), _merge(fb.gram_lines[g] for g in shared),
        f"Общих {len(shared)} из {union} токеновых n-грамм. "
        "Сходство — повод для ручного разбора, а не доказательство нарушения." + template_note,
    )


class SubmissionCatalog(Protocol):
    def get(self, submission_id: str) -> Submission | None: ...
    def by_assignment(self, assignment_id: str) -> Iterable[Submission]: ...
    def assignment(self, assignment_id: str) -> Assignment | None: ...


class InMemoryCatalog:
    def __init__(self, submissions: Iterable[Submission], assignments: Iterable[Assignment]) -> None:
        self._subs = {s.submission_id: s for s in submissions}
        self._assignments = {a.assignment_id: a for a in assignments}

    def get(self, submission_id: str) -> Submission | None:
        return self._subs.get(submission_id)

    def by_assignment(self, assignment_id: str) -> Iterator[Submission]:
        return (s for s in self._subs.values() if s.assignment_id == assignment_id)

    def assignment(self, assignment_id: str) -> Assignment | None:
        return self._assignments.get(assignment_id)


@dataclass(slots=True)
class InvertedIndex:
    version: str
    assignment_id: str
    postings: dict[Gram, set[str]]
    max_df: float

    @classmethod
    def build(cls, assignment_id: str, features: list[CodeFeatures], config_hash: str,
              max_df: float = 1.0) -> InvertedIndex:
        postings: dict[Gram, set[str]] = {}
        for f in features:
            for g in f.grams:
                postings.setdefault(g, set()).add(f.submission_id)
        limit = max_df * len(features)
        if max_df < 1.0:
            postings = {g: ids for g, ids in postings.items() if len(ids) <= limit}
        version = stable_hash({"config": config_hash, "max_df": max_df,
                               "docs": sorted(f.submission_id for f in features)})[:12]
        return cls(version, assignment_id, postings, max_df)

    def candidates(self, f: CodeFeatures) -> set[str]:
        found: set[str] = set()
        for g in f.grams:
            found |= self.postings.get(g, set())
        found.discard(f.submission_id)
        return found


@dataclass(frozen=True, slots=True)
class Candidate:
    submission_id: str
    student_id: str
    result: PairResult


@dataclass(slots=True)
class SimilarityService:
    catalog: SubmissionCatalog
    config: SimilarityConfig = field(default_factory=SimilarityConfig)
    _cache: dict[tuple[str, str], CodeFeatures] = field(default_factory=dict)
    comparisons: int = 0
    cache_hits: int = 0

    def features(self, submission: Submission) -> CodeFeatures:
        assignment = self.catalog.assignment(submission.assignment_id)
        if assignment is None:
            raise KeyError(f"неизвестное задание: {submission.assignment_id}")
        key = (submission_hash(submission), self.config.config_hash(assignment))
        cached = self._cache.get(key)
        if cached is not None:
            self.cache_hits += 1
            return cached
        features = extract_features(submission, assignment, self.config)
        self._cache[key] = features
        return features

    def _require(self, submission_id: str) -> Submission:
        sub = self.catalog.get(submission_id)
        if sub is None:
            raise KeyError(f"нет сдачи {submission_id}")
        return sub

    def compare_ids(self, a: str, b: str) -> PairResult:
        self.comparisons += 1
        return compare(self.features(self._require(a)), self.features(self._require(b)))

    def build_index(self, assignment_id: str, max_df: float = 1.0) -> InvertedIndex:
        assignment = self.catalog.assignment(assignment_id)
        if assignment is None:
            raise KeyError(assignment_id)
        feats = [self.features(s) for s in self.catalog.by_assignment(assignment_id)]
        return InvertedIndex.build(assignment_id, feats, self.config.config_hash(assignment), max_df)

    def top_k(self, submission_id: str, k: int = 5, *, index: InvertedIndex | None = None,
              include_same_student: bool = False) -> list[Candidate]:
        query = self._require(submission_id)
        qf = self.features(query)
        if index is not None and index.assignment_id != query.assignment_id:
            raise ValueError("индекс построен для другого задания")
        allowed = None if index is None else index.candidates(qf)
        found: list[Candidate] = []
        for other in self.catalog.by_assignment(query.assignment_id):
            if other.submission_id == submission_id:
                continue
            if other.student_id == query.student_id and not include_same_student:
                continue
            if allowed is not None and other.submission_id not in allowed:
                continue
            self.comparisons += 1
            result = compare(qf, self.features(other))
            if result.score is not None and result.score > 0:
                found.append(Candidate(other.submission_id, other.student_id, result))
        found.sort(key=lambda c: (-(c.result.score or 0.0), c.submission_id))
        return found[:k]
