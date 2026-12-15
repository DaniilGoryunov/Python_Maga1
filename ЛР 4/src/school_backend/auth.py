from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Role = Literal["student", "teacher"]


@dataclass(frozen=True, slots=True)
class Principal:
    user_id: str
    role: Role


class TokenAuth:
    def __init__(self, tokens: Mapping[str, Principal]) -> None:
        self._tokens = dict(tokens)

    @classmethod
    def from_json(cls, data: str) -> TokenAuth:
        tokens = {}
        for token, item in json.loads(data).items():
            if item.get("role") not in ("student", "teacher") or not item.get("user_id"):
                raise ValueError(f"неверная запись токена для {item.get('user_id')!r}")
            tokens[token] = Principal(item["user_id"], item["role"])
        return cls(tokens)

    @classmethod
    def from_file(cls, path: Path | str) -> TokenAuth:
        return cls.from_json(Path(path).read_text(encoding="utf-8"))

    def principal(self, token: str) -> Principal | None:
        return self._tokens.get(token)
