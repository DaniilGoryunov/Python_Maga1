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
    def from_file(cls, path: Path | str) -> TokenAuth:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        tokens = {}
        for token, item in raw.items():
            if item.get("role") not in ("student", "teacher") or not item.get("user_id"):
                raise ValueError(f"неверная запись токена для {item.get('user_id')!r}")
            tokens[token] = Principal(item["user_id"], item["role"])
        return cls(tokens)

    def principal(self, token: str) -> Principal | None:
        return self._tokens.get(token)
