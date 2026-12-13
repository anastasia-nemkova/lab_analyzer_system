"""Доменные модели системы"""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, Literal

FeatureStatus = Literal["ok", "syntax_error", "too_large"]
ResultStatus = Literal["ok", "insufficient_data"]

@dataclass(frozen=True, slots=True)
class AIDeclaration:
    """Декларация использования ИИ при написании работы"""
    used: bool
    tool: str | None
    purpose: str | None
    verified_by_student: bool

@dataclass(frozen=True, slots=True)
class Submission:
    """Неизменяемая версия сданной работы студента"""
    schema_version: int
    submission_id: str
    student_id: str
    assignment_id: str
    submitted_at: str  
    text: str
    code: str
    template_id: str | None
    ai_declaration: AIDeclaration

@dataclass(frozen=True, slots=True)
class Assignment:
    """Требования к лабораторной работе"""
    assignment_id: str
    allowed_template: str
    requirements: tuple[str, ...]

@dataclass(frozen=True, slots=True)
class Evidence:
    """Ссылка на строки исходного содержимого"""
    submission_id: str
    field: Literal["text", "code"]
    start_line: int
    end_line: int

@dataclass(frozen=True, slots=True)
class Finding:
    """Наблюдение анализатора о сдаче"""
    kind: Literal["similarity", "rubric_feedback", "processing_error"]
    score: float | None
    evidence: tuple[Evidence, ...]
    explanation: str

@dataclass(frozen=True, slots=True)
class AnalysisReport:
    """Отчёт анализатора о результатах проверки сдачи"""
    report_id: str
    submission_id: str
    submission_hash: str
    analyzer_id: str
    analyzer_version: str
    config_hash: str
    findings: tuple[Finding, ...]
    created_at: str
    review_required: bool

@dataclass(frozen=True, slots=True)
class AnalysisContext:
    """Контекст выполнения анализа"""
    assignment: Assignment
    mode: Literal["baseline", "stub"] = "baseline"
    config_version: str = "1"

    def config_payload(self) -> dict[str, object]:
        return {
            "assignment": asdict(self.assignment),
            "mode": self.mode,
            "config_version": self.config_version,
        }

@dataclass(frozen=True, slots=True)
class Span:
    """Диапазон строк исходника"""

    start_line: int
    end_line: int


@dataclass(frozen=True, slots=True)
class FeatureDocument:
    """
    Признаки одной сдачи
    """

    submission_id: str
    student_id: str
    assignment_id: str
    content_hash: str
    status: FeatureStatus
    features: Mapping[str, Span]
    template_spans: tuple[Span, ...] = ()


@dataclass(frozen=True, slots=True)
class MatchEvidence:
    left: Span
    right: Span


@dataclass(frozen=True, slots=True)
class PairResult:
    """
    Результат сравнения двух работ
    """

    left_id: str
    right_id: str
    score: float | None
    status: ResultStatus
    reason: str | None
    shared: int
    union: int
    evidence: tuple[MatchEvidence, ...]
    left_template: tuple[Span, ...]
    right_template: tuple[Span, ...]
    review_required: bool
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class TopKResult:
    query_id: str
    status: ResultStatus
    hits: tuple[PairResult, ...]
    compared: int
    undefined: int
    same_student_versions: tuple[str, ...] = ()
    config_hash: str = ""
    mode: str = "full"
    index_version: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)