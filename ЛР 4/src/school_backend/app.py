from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .analyzers import AnalyzerFactory, AnalyzerRegistry, DeclarationAnalyzer, LengthAnalyzer, TemplateAnalyzer
from .errors import ConfigError
from .intake import IntakeService
from .models import Assignment
from .repositories import InMemorySubmissionRepository, SubmissionRepository
from .services import AnalysisService

AVAILABLE_ANALYZERS: Mapping[str, AnalyzerFactory] = {
    "length": LengthAnalyzer,
    "template": TemplateAnalyzer,
    "declaration": DeclarationAnalyzer,
}


@dataclass(frozen=True, slots=True)
class AppConfig:
    assignments: tuple[Assignment, ...]
    analyzers: tuple[str, ...] = ("length", "template")


@dataclass(frozen=True, slots=True)
class Application:
    intake: IntakeService
    analysis: AnalysisService
    registry: AnalyzerRegistry


def load_assignments(path: Path | str) -> tuple[Assignment, ...]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return tuple(
        Assignment(item["assignment_id"], item["allowed_template"], tuple(item.get("requirements", ())))
        for item in data
    )


def build_application(
    config: AppConfig,
    *,
    repository: SubmissionRepository | None = None,
    factories: Mapping[str, AnalyzerFactory] = AVAILABLE_ANALYZERS,
) -> Application:
    unknown = [name for name in config.analyzers if name not in factories]
    if unknown:
        raise ConfigError(f"неизвестные анализаторы в конфигурации: {unknown}")
    if len(set(config.analyzers)) != len(config.analyzers):
        raise ConfigError("анализатор указан в конфигурации дважды")
    ids = [a.assignment_id for a in config.assignments]
    if len(set(ids)) != len(ids):
        raise ConfigError("повторяющийся assignment_id")

    registry = AnalyzerRegistry()
    for name in config.analyzers:
        registry.register(name, factories[name])
        if registry.create(name).analyzer_id != name:
            raise ConfigError(f"фабрика {name} создаёт анализатор с другим analyzer_id")

    repo = repository if repository is not None else InMemorySubmissionRepository()
    assignments = {a.assignment_id: a for a in config.assignments}
    return Application(IntakeService(repo), AnalysisService(repo, registry, assignments), registry)
