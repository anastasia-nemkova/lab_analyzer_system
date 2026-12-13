"""Функции baseline-сравнения: Jaccard, правила пар и формирование evidence"""

from collections.abc import Set

from lab_analyzer.config import SimilarityConfig
from lab_analyzer.models import FeatureDocument, MatchEvidence, PairResult


def jaccard(a: Set[str], b: Set[str]) -> float | None:
    """|A∩B| / |A∪B|; при пустом объединении возвращает None"""
    shared = len(a & b)
    union = len(a) + len(b) - shared
    return shared / union if union else None


def eligible_inter_student(a: FeatureDocument, b: FeatureDocument) -> bool:
    """Допустимая межстуденческая пара: одно задание, разные студенты"""
    return (
        a.submission_id != b.submission_id
        and a.assignment_id == b.assignment_id
        and a.student_id != b.student_id
    )


def compare_documents(
    left: FeatureDocument,
    right: FeatureDocument,
    config: SimilarityConfig,
    config_hash: str | None = None,
) -> PairResult:
    """Сравнивает две сдачи с формированием детерминированного evidence"""
    reason: str | None = None
    for document in (left, right):
        if document.status != "ok":
            reason = f"{document.submission_id}: {document.status}"
            break

    score: float | None = None
    shared: set[str] = set()
    union = 0
    if reason is None:
        shared = left.features.keys() & right.features.keys()
        union = len(left.features) + len(right.features) - len(shared)
        if union:
            score = len(shared) / union
        else:
            reason = "нет признаков в обеих работах"

    ordered = sorted(
        shared, key=lambda f: (left.features[f].start_line, right.features[f].start_line, f)
    )
    evidence: list[MatchEvidence] = []
    seen_evidence: set[MatchEvidence] = set()
    for feature in ordered:
        if len(evidence) >= config.evidence_limit:
            break
        item = MatchEvidence(left.features[feature], right.features[feature])
        if item not in seen_evidence:
            seen_evidence.add(item)
            evidence.append(item)

    return PairResult(
        left_id=left.submission_id,
        right_id=right.submission_id,
        score=score,
        status="ok" if score is not None else "insufficient_data",
        reason=reason,
        shared=len(shared),
        union=union,
        evidence=tuple(evidence),
        left_template=left.template_spans,
        right_template=right.template_spans,
        review_required=score is not None and score >= config.threshold,
        config_hash=config_hash or config.config_hash,
    )