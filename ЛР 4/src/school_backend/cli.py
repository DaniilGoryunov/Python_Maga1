from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from .app import AVAILABLE_ANALYZERS, AppConfig, build_application, load_assignments
from .errors import AnalysisFailure, ConfigError
from .sources import JSONLSource


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="school-backend")
    parser.add_argument("--assignments", default="data/assignments.json")
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="импорт JSONL, вывод accepted/duplicate/errors")
    imp.add_argument("path")
    ana = sub.add_parser("analyze", help="импорт и запуск анализатора по каждой принятой сдаче")
    ana.add_argument("path")
    ana.add_argument("--analyzer", default="length", choices=sorted(AVAILABLE_ANALYZERS))
    args = parser.parse_args(argv)

    try:
        config = AppConfig(load_assignments(Path(args.assignments)), tuple(AVAILABLE_ANALYZERS))
        app = build_application(config)
    except (OSError, ConfigError, KeyError, json.JSONDecodeError) as exc:
        print(f"ошибка конфигурации: {exc}", file=sys.stderr)
        return 2

    with JSONLSource(args.path).open() as records:
        report = app.intake.import_records(records)
    result: dict[str, object] = report.to_dict()

    if args.command == "analyze":
        reports: list[object] = []
        for submission_id in report.accepted:
            try:
                reports.append(asdict(app.analysis.run(submission_id, args.analyzer)))
            except AnalysisFailure as exc:
                reports.append({"submission_id": submission_id, "error": str(exc)})
        result["reports"] = reports

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
