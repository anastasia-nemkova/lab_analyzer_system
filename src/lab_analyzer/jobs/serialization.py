"""Сериализация и десериализация моделей для передачи между процессами"""

from dataclasses import asdict
from typing import Any

from lab_analyzer.models import (
    AIDeclaration,
    AnalysisContext,
    AnalysisReport,
    Assignment,
    Evidence,
    Finding,
    Submission,
)


def submission_to_dict(submission: Submission) -> dict[str, Any]:
    return asdict(submission)

def submission_from_dict(data: dict[str, Any]) -> Submission:
    declaration_data = data["ai_declaration"]
    return Submission(
        **{
            **data,
            "ai_declaration": AIDeclaration(**declaration_data),
        }
    )

def context_to_dict(context: AnalysisContext) -> dict[str, Any]:
    return context.config_payload()

def context_from_dict(data: dict[str, Any]) -> AnalysisContext:
    assignment_data = data["assignment"]
    return AnalysisContext(
        assignment=Assignment(
            assignment_id=assignment_data["assignment_id"],
            allowed_template=assignment_data["allowed_template"],
            requirements=tuple(assignment_data["requirements"]),
        ),
        mode=data["mode"],
        config_version=data["config_version"],
    )

def report_to_json(report: AnalysisReport) -> dict[str, Any]:
    return asdict(report)

def report_from_dict(data: dict[str, Any]) -> AnalysisReport:
    findings = tuple(
        Finding(
            kind=item["kind"],
            score=item["score"],
            evidence=tuple(Evidence(**ev) for ev in item["evidence"]),
            explanation=item["explanation"],
        )
        for item in data["findings"]
    )
    return AnalysisReport(**{**data, "findings": findings})