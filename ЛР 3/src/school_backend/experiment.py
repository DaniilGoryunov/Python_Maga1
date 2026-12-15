from __future__ import annotations

import argparse
import json
import platform
import random
import statistics
import sys
import time
import tracemalloc
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .app import load_assignments
from .dto import parse_submission
from .models import Assignment, Submission
from .similarity import InMemoryCatalog, SimilarityConfig, SimilarityService

SEED = 42


def iter_jsonl(path: Path) -> Iterator[dict]:
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


def iter_corpus(path: Path) -> Iterator[tuple[dict, Submission]]:
    for row in iter_jsonl(path):
        yield {k: v for k, v in row.items() if k != "submission"}, parse_submission(row["submission"])


@dataclass(frozen=True, slots=True)
class Metrics:
    threshold: float
    tp: int
    fp: int
    fn: int
    tn: int
    undetermined: int
    precision: float
    recall: float
    f1: float
    undetermined_share: float


def evaluate(scores: list[tuple[float | None, bool]], threshold: float) -> Metrics:
    tp = fp = fn = tn = und = 0
    for score, related in scores:
        if score is None:
            und += 1
            continue
        predicted = score >= threshold
        tp += predicted and related
        fp += predicted and not related
        fn += (not predicted) and related
        tn += (not predicted) and not related
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return Metrics(threshold, tp, fp, fn, tn, und, round(precision, 3), round(recall, 3), round(f1, 3),
                   round(und / len(scores), 3) if scores else 0.0)


def tune_threshold(scores: list[tuple[float | None, bool]]) -> float:
    candidates = sorted({s for s, _ in scores if s is not None})
    return max(candidates, key=lambda t: (evaluate(scores, t).f1, t)) if candidates else 1.0


def quality(service: SimilarityService, pairs: list[dict]) -> dict:
    split_scores: dict[str, list[tuple[float | None, bool]]] = {"tune": [], "eval": []}
    per_pair = []
    for p in pairs:
        r = service.compare_ids(p["a"], p["b"])
        split_scores[p["split"]].append((r.score, p["derivation_relation"]))
        per_pair.append({**p, "score": None if r.score is None else round(r.score, 3), "status": r.status,
                         "evidence_a": r.evidence_a, "evidence_b": r.evidence_b, "explanation": r.explanation})
    threshold = tune_threshold(split_scores["tune"])
    eval_metrics = evaluate(split_scores["eval"], threshold)
    errors = [p for p in per_pair if p["split"] == "eval" and p["score"] is not None
              and (p["score"] >= threshold) != p["derivation_relation"]]
    return {"method": service.config.method, "threshold": round(threshold, 3),
            "tune": asdict(evaluate(split_scores["tune"], threshold)), "eval": asdict(eval_metrics),
            "eval_errors": errors, "pairs": per_pair}


def check_no_family_leak(meta: dict[str, dict]) -> None:
    by_family: dict[str, set[str]] = {}
    for m in meta.values():
        by_family.setdefault(m["family_id"], set()).add(m["split"])
    leaked = [f for f, splits in by_family.items() if len(splits) > 1]
    if leaked:
        raise ValueError(f"семейства в обеих частях разбиения: {leaked}")


def candidate_filtering(service: SimilarityService, assignments: list[str], threshold: float,
                        max_df: float) -> dict:
    full_pairs: set[tuple[str, str]] = set()
    idx_pairs: set[tuple[str, str]] = set()
    stats = {"full": {"comparisons": 0, "seconds": 0.0}, "index": {"comparisons": 0, "seconds": 0.0}}
    versions = {}
    for assignment_id in assignments:
        index = service.build_index(assignment_id, max_df=max_df)
        versions[assignment_id] = index.version
        ids = [s.submission_id for s in service.catalog.by_assignment(assignment_id)]
        for mode, target, idx in (("full", full_pairs, None), ("index", idx_pairs, index)):
            before = service.comparisons
            start = time.perf_counter()
            for sid in ids:
                for c in service.top_k(sid, k=len(ids), index=idx):
                    if c.result.score is not None and c.result.score >= threshold:
                        target.add((sid, c.submission_id))
            stats[mode]["seconds"] += time.perf_counter() - start
            stats[mode]["comparisons"] += service.comparisons - before
    recall = len(full_pairs & idx_pairs) / len(full_pairs) if full_pairs else 1.0
    return {"max_df": max_df, "index_versions": versions, "reference_pairs": len(full_pairs),
            "candidate_recall": round(recall, 3), **stats,
            "speedup": round(stats["full"]["seconds"] / stats["index"]["seconds"], 2)
            if stats["index"]["seconds"] else None}


def synthetic(base: list[Submission], n: int, rng: random.Random) -> list[Submission]:
    out = []
    for i in range(n):
        src = base[i % len(base)]
        code = src.code.replace("solve", f"solve_{rng.randrange(1000)}")
        out.append(replace(src, submission_id=f"syn-{i:05d}", student_id=f"syn-student-{i:05d}", code=code))
    return out


def scale_run(base: list[Submission], assignments: list[Assignment], n: int, queries: int,
              max_df: float) -> dict[str, float]:
    subs = synthetic(base, n, random.Random(SEED))
    service = SimilarityService(InMemoryCatalog(subs, assignments))
    t0 = time.perf_counter()
    for s in subs:
        service.features(s)
    t1 = time.perf_counter()
    indexes = {a.assignment_id: service.build_index(a.assignment_id, max_df=max_df) for a in assignments}
    t2 = time.perf_counter()
    picked = subs[:queries]
    before = service.comparisons
    for s in picked:
        service.top_k(s.submission_id, k=5)
    t3 = time.perf_counter()
    full_cmp = service.comparisons - before
    before = service.comparisons
    for s in picked:
        service.top_k(s.submission_id, k=5, index=indexes[s.assignment_id])
    t4 = time.perf_counter()
    return {"features_s": t1 - t0, "index_build_s": t2 - t1, "topk_full_s": t3 - t2, "topk_index_s": t4 - t3,
            "full_comparisons": full_cmp, "index_comparisons": service.comparisons - before}


def scale_benchmark(base: list[Submission], assignments: list[Assignment], sizes: Sequence[int],
                    repeats: int, queries: int, max_df: float) -> list[dict]:
    rows = []
    for n in sizes:
        runs = [scale_run(base, assignments, n, queries, max_df) for _ in range(repeats)]
        tracemalloc.start()
        scale_run(base, assignments, n, queries, max_df)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        row: dict[str, float | int] = {"records": n, "repeats": repeats}
        for key in runs[0]:
            row[key + "_median"] = round(statistics.median(r[key] for r in runs), 4)
        row["peak_memory_mb"] = round(peak / 2**20, 2)
        rows.append(row)
    return rows


def run_experiment(data_dir: Path, sizes: Sequence[int], repeats: int, max_df: float) -> dict:
    assignments = list(load_assignments(data_dir / "assignments.json"))
    meta: dict[str, dict] = {}
    subs: list[Submission] = []
    for m, s in iter_corpus(data_dir / "corpus.jsonl"):
        meta[s.submission_id] = m
        subs.append(s)
    check_no_family_leak(meta)
    pairs = list(iter_jsonl(data_dir / "pairs.jsonl"))
    catalog = InMemoryCatalog(subs, assignments)

    methods = [quality(SimilarityService(catalog, SimilarityConfig(normalize_identifiers=norm)), pairs)
               for norm in (False, True)]
    best = max(methods, key=lambda m: m["tune"]["f1"])
    service = SimilarityService(catalog, SimilarityConfig(normalize_identifiers=best["method"] == "normalized"))
    ids = [a.assignment_id for a in assignments]
    filtering = [candidate_filtering(service, ids, best["threshold"], df) for df in (1.0, max_df)]

    raw_threshold = methods[0]["threshold"]
    with_tpl_service = SimilarityService(catalog, SimilarityConfig())
    no_tpl = InMemoryCatalog(subs, [replace(a, allowed_template="") for a in assignments])
    ablation_service = SimilarityService(no_tpl, SimilarityConfig())
    ablation = []
    for p in (p for p in pairs if p["template_only"]):
        with_tpl = with_tpl_service.compare_ids(p["a"], p["b"]).score or 0.0
        without = ablation_service.compare_ids(p["a"], p["b"]).score or 0.0
        ablation.append({"pair_id": p["pair_id"], "a": p["a"], "b": p["b"], "method": "raw",
                         "threshold": raw_threshold,
                         "score_template_excluded": round(with_tpl, 3),
                         "score_template_included": round(without, 3),
                         "false_positive_with_exclusion": with_tpl >= raw_threshold,
                         "false_positive_without_exclusion": without >= raw_threshold})
    return {
        "environment": {"python": sys.version.split()[0], "platform": platform.platform(),
                        "seed": SEED, "repeats": repeats, "n": 3},
        "corpus": {"submissions": len(subs), "pairs": len(pairs),
                   "template_only_pairs": sum(p["template_only"] for p in pairs)},
        "quality": methods,
        "candidate_filtering": filtering,
        "template_ablation": ablation,
        "scale": scale_benchmark(subs, assignments, sizes, repeats, queries=20, max_df=max_df),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="school-backend-lr2")
    parser.add_argument("--data", default="data/lr2")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--sizes", default="100,1000,5000")
    run.add_argument("--repeats", type=int, default=3)
    run.add_argument("--max-df", type=float, default=0.5)
    run.add_argument("--out", default="results/lr2_experiment.json")
    topk = sub.add_parser("topk")
    topk.add_argument("submission_id")
    topk.add_argument("-k", type=int, default=5)
    topk.add_argument("--normalized", action="store_true")
    topk.add_argument("--index", action="store_true")
    args = parser.parse_args(argv)
    data = Path(args.data)

    if args.command == "topk":
        subs = [s for _, s in iter_corpus(data / "corpus.jsonl")]
        service = SimilarityService(InMemoryCatalog(subs, load_assignments(data / "assignments.json")),
                                    SimilarityConfig(normalize_identifiers=args.normalized))
        query = service.catalog.get(args.submission_id)
        if query is None:
            print(f"нет сдачи {args.submission_id}", file=sys.stderr)
            return 2
        index = service.build_index(query.assignment_id) if args.index else None
        result = [{"submission_id": c.submission_id, "score": round(c.result.score or 0, 3),
                   "evidence_query": c.result.evidence_a, "evidence_candidate": c.result.evidence_b,
                   "explanation": c.result.explanation}
                  for c in service.top_k(args.submission_id, args.k, index=index)]
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    sizes = [int(x) for x in args.sizes.split(",")]
    report = run_experiment(data, sizes, args.repeats, args.max_df)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    for m in report["quality"]:
        print(m["method"], "threshold", m["threshold"], "eval", m["eval"])
    for f in report["candidate_filtering"]:
        print("max_df", f["max_df"], "recall", f["candidate_recall"], "speedup", f["speedup"])
    for a in report["template_ablation"]:
        print("template", a)
    for row in report["scale"]:
        print(row)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
