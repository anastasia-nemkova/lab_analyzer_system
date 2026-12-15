"""
Учебная аутентификация: фиксированные непрозрачные токены из локальной конфигурации
"""

import hmac
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from lab_analyzer.errors import ConfigError, SubmissionError
from lab_analyzer.parsing import decode_json

Role = Literal["student", "teacher"]


@dataclass(frozen=True, slots=True)
class Principal:
    role: Role
    subject: str  # student_id для студента, имя преподавателя для teacher
    assignments: frozenset[str] = frozenset()  # задания преподавателя

    def can_view(self, student_id: str, assignment_id: str) -> bool:
        """Student видит свою сдачу, Teacher — сдачи своих заданий"""
        if self.role == "student":
            return student_id == self.subject
        return assignment_id in self.assignments


class TokenAuth:
    def __init__(self, tokens: dict[str, Principal]) -> None:
        self._tokens = tokens

    def authenticate(self, token: str | None) -> Principal | None:
        if not token:
            return None
        found: Principal | None = None
        for known, principal in self._tokens.items():
            if hmac.compare_digest(known.encode(), token.encode()):
                found = principal
        return found


def parse_auth(raw: dict[str, Any]) -> TokenAuth:
    tokens: dict[str, Principal] = {}
    try:
        for token, entry in raw["tokens"].items():
            role = entry["role"]
            if role not in ("student", "teacher"):
                raise ValueError(f"Неизвестная роль: {role!r}")
            if not token.strip() or not entry["subject"].strip():
                raise ValueError("Токен и subject не могут быть пустыми")
            tokens[token] = Principal(
                role, entry["subject"], frozenset(entry.get("assignments", ()))
            )
    except (KeyError, AttributeError, TypeError, ValueError) as exc:
        raise ConfigError("auth", f"Некорректная конфигурация токенов: {exc}") from exc
    return TokenAuth(tokens)


def load_auth(path: Path) -> TokenAuth:
    try:
        return parse_auth(decode_json(path.read_text(encoding="utf-8")))
    except SubmissionError as exc:
        raise ConfigError("auth", exc.message) from exc
