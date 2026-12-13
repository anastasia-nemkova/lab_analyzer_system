"""Потоковая загрузка записей из источника"""

from dataclasses import dataclass, field
from typing import Any

from lab_analyzer.errors import SubmissionError
from lab_analyzer.services import SubmissionService
from lab_analyzer.similarity_service import BaselineSimilarityService
from lab_analyzer.sources import SubmissionSource


@dataclass
class StreamLoadSummary:
    loaded: list[str] = field(default_factory=list)
    duplicate: list[str] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)


def stream_load_submissions(
    source: SubmissionSource,
    intake: SubmissionService,
    similarity: BaselineSimilarityService,
) -> StreamLoadSummary:
    """Читает записи потоково через генератор источника"""
    summary = StreamLoadSummary()
    with source.open() as records:
        for record in records:
            error = record.error
            if error is None:
                assert record.raw is not None
                try:
                    accepted = intake.accept(record.raw)
                    if accepted.status == "duplicate":
                        summary.duplicate.append(accepted.submission_id)
                    else:
                        similarity.register_submission(accepted.submission_id)
                        summary.loaded.append(accepted.submission_id)
                    continue
                except SubmissionError as exc:
                    error = exc
                except UnicodeError:
                    error = SubmissionError(
                        "schema_error", "json", "Строка содержит символы вне UTF-8"
                    )
            summary.errors.append({"line_no": record.line_no, **error.to_dict()})
    return summary