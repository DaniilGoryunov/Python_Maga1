from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Protocol

from .errors import SubmissionError


@dataclass(frozen=True, slots=True)
class SourceRecord:
    line_no: int
    raw: object | None
    error: SubmissionError | None = None


class SubmissionSource(Protocol):
    def open(self) -> AbstractContextManager[Iterator[SourceRecord]]: ...


class InMemorySource:
    def __init__(self, items: Sequence[object]) -> None:
        self._items = list(items)

    @contextmanager
    def open(self) -> Iterator[Iterator[SourceRecord]]:
        yield (SourceRecord(no, raw) for no, raw in enumerate(self._items, 1))


class JSONLSource:
    def __init__(self, path: Path | str, opener: Callable[..., IO[str]] = open) -> None:
        self._path = Path(path)
        self._opener = opener

    @contextmanager
    def open(self) -> Iterator[Iterator[SourceRecord]]:
        handle = self._opener(self._path, encoding="utf-8")
        try:
            yield self._read(handle)
        finally:
            handle.close()

    @staticmethod
    def _read(handle: IO[str]) -> Iterator[SourceRecord]:
        for line_no, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                yield SourceRecord(line_no, json.loads(line))
            except json.JSONDecodeError as exc:
                yield SourceRecord(line_no, None, SubmissionError("invalid_json", "line", exc.msg))
