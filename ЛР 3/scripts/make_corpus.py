from __future__ import annotations

import ast
import json
import re
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "data" / "lr2"

TEMPLATES = {
    "assignment-01": "from typing import Iterable\n\n\ndef read_input() -> list[int]:\n"
                     "    return [int(x) for x in input().split()]\n",
    "assignment-02": "import sys\n\n\ndef read_text() -> str:\n    return sys.stdin.read()\n",
}

FAMILIES = {
    "F1": ("assignment-01", True, "tune", '''
def solve(values: Iterable[int]) -> int:
    total = 0
    for value in values:
        if value >= 0:
            total += value * value
    return total
'''),
    "F2": ("assignment-01", True, "tune", '''
def solve(values: Iterable[int]) -> int:
    return sum(x ** 2 for x in values if x >= 0)
'''),
    "F3": ("assignment-01", True, "eval", '''
def solve(numbers):
    positives = list(filter(lambda n: n >= 0, numbers))
    squares = map(lambda n: n * n, positives)
    result = 0
    for s in squares:
        result = result + s
    return result
'''),
    "F4": ("assignment-01", True, "eval", '''
def square(n: int) -> int:
    return n * n


def solve(data: Iterable[int]) -> int:
    acc = 0
    items = sorted(data)
    i = len(items) - 1
    while i >= 0 and items[i] >= 0:
        acc += square(items[i])
        i -= 1
    return acc
'''),
    "F5": ("assignment-02", True, "tune", '''
def solve(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for word in text.lower().split():
        counts[word] = counts.get(word, 0) + 1
    return counts
'''),
    "F6": ("assignment-02", False, "tune", '''
from collections import Counter


def solve(text: str) -> dict[str, int]:
    return dict(Counter(text.lower().split()))
'''),
    "F7": ("assignment-02", True, "eval", '''
def solve(text):
    words = text.lower().split()
    result = {}
    for w in sorted(set(words)):
        result[w] = words.count(w)
    return result
'''),
    "F8": ("assignment-02", False, "eval", '''
import re


def tokenize_words(raw: str) -> list[str]:
    return re.findall(r"\\w+", raw.lower())


def solve(text: str) -> dict[str, int]:
    freq = {}
    for token in tokenize_words(text):
        if token in freq:
            freq[token] += 1
        else:
            freq[token] = 1
    return freq
'''),
}


def reformat(code: str) -> str:
    out = []
    for line in code.splitlines():
        if line.startswith("def "):
            out.append("# моё решение")
        out.append(line.replace(" = ", "=").replace(" + ", "+"))
        if line.strip().startswith("return"):
            out.append("")
    return "\n".join(out) + "\n"


def rename(code: str, family: str) -> str:
    names: set[str] = set()
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.FunctionDef) and node.name != "solve":
            names.add(node.name)
    mapping = {name: f"{family.lower()}_v{i}" for i, name in enumerate(sorted(names))}
    return re.sub(r"\b[A-Za-z_]\w*\b", lambda m: mapping.get(m.group(0), m.group(0)), code)


def make_submission(sid: str, student: str, assignment: str, code: str, minute: int) -> dict:
    return {
        "schema_version": 1, "submission_id": sid, "student_id": student, "assignment_id": assignment,
        "submitted_at": f"2026-10-15T10:{minute:02d}:00+03:00",
        "text": "Решение задания, проверено на примерах.", "code": code,
        "template_id": None, "ai_declaration": {"used": False, "tool": None, "purpose": None,
                                                "verified_by_student": True},
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    members: dict[str, dict[str, str]] = {}
    minute = 0
    for no, (family, (assignment, uses_tpl, split, body)) in enumerate(FAMILIES.items()):
        solution = body.lstrip("\n")
        prefix = TEMPLATES[assignment] + "\n\n" if uses_tpl else ""
        base_code = prefix + solution
        variants = {
            "original": (base_code, None),
            "exact_copy": (base_code, "original"),
            "reformat": (prefix + reformat(solution), "original"),
            "rename": (prefix + rename(solution, family), "original"),
        }
        members[family] = {}
        for k, (variant, (code, parent)) in enumerate(variants.items()):
            sid = f"lr2-{family.lower()}-{variant}"
            student = f"student-{no * 4 + k + 10:02d}"
            minute += 1
            rows.append({"family_id": family, "variant": variant, "derived_from": parent, "split": split,
                         "submission": make_submission(sid, student, assignment, code, minute)})
            members[family][variant] = sid
        if family in ("F1", "F5"):
            minute += 1
            code = base_code + "\n# вторая версия: добавлен комментарий\n"
            rows.append({"family_id": family, "variant": "same_student_v2", "derived_from": "original",
                         "split": split, "submission": make_submission(
                             f"lr2-{family.lower()}-v2", f"student-{no * 4 + 10:02d}", assignment, code, minute)})

    pairs: list[dict] = []

    def add(a: str, b: str, family_a: str, family_b: str, kind: str) -> None:
        assignment, tpl_a, split, _ = FAMILIES[family_a]
        _, tpl_b, split_b, _ = FAMILIES[family_b]
        assert split == split_b, "семейства пары должны быть в одной части разбиения"
        related = family_a == family_b
        pairs.append({"pair_id": f"p{len(pairs) + 1:03d}", "a": a, "b": b, "assignment_id": assignment,
                      "kind": kind, "derivation_relation": related,
                      "template_only": (not related) and tpl_a and tpl_b, "split": split})

    for family, m in members.items():
        add(m["original"], m["exact_copy"], family, family, "exact_copy")
        add(m["original"], m["reformat"], family, family, "reformat")
        add(m["original"], m["rename"], family, family, "rename")
        add(m["exact_copy"], m["rename"], family, family, "rename")
    for fa, fb in (("F1", "F2"), ("F3", "F4"), ("F5", "F6"), ("F7", "F8")):
        for va, vb in (("original", "original"), ("original", "rename"), ("reformat", "exact_copy"),
                       ("rename", "reformat")):
            add(members[fa][va], members[fb][vb], fa, fb, "independent")

    with (OUT / "corpus.jsonl").open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    with (OUT / "pairs.jsonl").open("w", encoding="utf-8") as f:
        for pair in pairs:
            f.write(json.dumps(pair, ensure_ascii=False) + "\n")
    (OUT / "assignments.json").write_text(json.dumps(
        [{"assignment_id": a, "allowed_template": t, "requirements": ["Есть функция solve"]}
         for a, t in TEMPLATES.items()], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"сдач: {len(rows)}, пар: {len(pairs)}, "
          f"template_only: {sum(p['template_only'] for p in pairs)}")


if __name__ == "__main__":
    main()
