"""Тесты инвертированного индекса, отсечения кандидатов и сценариев сравнения"""

from typing import Any

import pytest

from lab_analyzer.config import SimilarityConfig, TemplateSpec
from lab_analyzer.errors import AnalysisFailure
from lab_analyzer.index import InvertedSimilarityIndex
from lab_analyzer.parsing import parse_submission
from lab_analyzer.repositories import InMemorySubmissionRepository
from lab_analyzer.services import SubmissionService
from lab_analyzer.similarity_features import extract_features
from lab_analyzer.similarity_service import BaselineSimilarityService
from tests.cases import (
    SIM_BASE,
    SIM_FORMATTED,
    SIM_INDEPENDENT,
    SIM_RENAMED,
    SIM_TEMPLATE,
    sim_raw,
)


def _build_service(
    items: list[dict[str, Any]],
    *,
    max_posting_ratio: float = 0.5,
    **config: Any,
) -> tuple[BaselineSimilarityService, SubmissionService]:
    repo = InMemorySubmissionRepository()
    intake = SubmissionService(repo)
    svc = BaselineSimilarityService(
        repo,
        SimilarityConfig(**config),
        max_posting_ratio=max_posting_ratio,
    )
    for item in items:
        accepted = intake.accept(item)
        if accepted.status == "accepted":
            svc.register_submission(accepted.submission_id)
    return svc, intake


def test_incremental_index_matches_rebuilt_index() -> None:
    items = [
        sim_raw("q", SIM_BASE, "alice"),
        sim_raw("copy", SIM_BASE, "bob"),
        sim_raw("renamed", SIM_RENAMED, "carol"),
        sim_raw("independent", SIM_INDEPENDENT, "dave"),
        sim_raw("version", SIM_FORMATTED, "alice"),
        sim_raw("other-task", SIM_BASE, "erin", assignment_id="assignment-02"),
    ]
    step_svc, intake = _build_service(items[:3])
    for item in items[3:]:
        accepted = intake.accept(item)
        if accepted.status == "accepted":
            step_svc.register_submission(accepted.submission_id)

    assert step_svc.remove_submission("independent") is True
    assert step_svc.remove_submission("independent") is False

    rebuilt_svc, _ = _build_service([row for row in items if row["submission_id"] != "independent"])
    assert step_svc.index.version == rebuilt_svc.index.version

    step_manifest = step_svc.index.manifest()
    rebuilt_manifest = rebuilt_svc.index.manifest()
    assert (step_manifest["features"], step_manifest["postings"]) == (
        rebuilt_manifest["features"],
        rebuilt_manifest["postings"],
    )

    step_ids = [h.right_id for h in step_svc.top_k("q", 10, "index").hits]
    rebuilt_ids = [h.right_id for h in rebuilt_svc.top_k("q", 10, "index").hits]
    assert step_ids == rebuilt_ids


def test_full_scan_and_exact_index_agree_on_ranking() -> None:
    items = [
        sim_raw("q", SIM_BASE, "alice"),
        sim_raw("copy", SIM_BASE, "bob"),
        sim_raw("renamed", SIM_RENAMED, "carol"),
        sim_raw("independent", SIM_INDEPENDENT, "dave"),
    ]
    svc, _ = _build_service(items, method="normalized")
    full_ids = [h.right_id for h in svc.top_k("q", 10, "full").hits]
    index_ids = [h.right_id for h in svc.top_k("q", 10, "index").hits]
    assert full_ids == index_ids
    assert full_ids[0] == "copy"
    assert svc.verify_index_consistency("q", k=10) is True


def test_pruned_candidates_are_subset_and_min_shared_filters() -> None:
    items = [
        sim_raw("q", SIM_BASE, "alice"),
        sim_raw("copy", SIM_BASE, "bob"),
        sim_raw("renamed", SIM_RENAMED, "carol"),
        sim_raw("independent", SIM_INDEPENDENT, "dave"),
    ]
    svc, _ = _build_service(items, method="normalized")
    query_doc = svc.index.get("q")
    assert query_doc is not None

    all_cands = svc.index.candidates(query_doc)
    strict_pruned = svc.index.candidates(query_doc, max_posting_ratio=0.1)
    assert strict_pruned <= all_cands
    assert svc.index.candidates(query_doc, min_shared=10_000) == set()


def test_stale_top_k_cache_invalidates_after_add_and_remove() -> None:
    svc, intake = _build_service(
        [sim_raw("q", SIM_BASE, "alice"), sim_raw("far", SIM_INDEPENDENT, "bob")],
        method="normalized",
    )
    first_res = svc.top_k("q", k=5, mode="index")
    assert svc.top_k("q", k=5, mode="index") is first_res
    assert svc.top_cache.hits == 1

    ver_before = svc.index.version
    accepted = intake.accept(sim_raw("copy", SIM_BASE, "carol"))
    assert accepted.status == "accepted"
    svc.register_submission("copy")
    assert svc.index.version != ver_before

    updated_res = svc.top_k("q", k=5, mode="index")
    assert updated_res.hits[0].right_id == "copy"

    assert svc.remove_submission("copy") is True
    after_remove = svc.top_k("q", k=5, mode="index")
    assert [h.right_id for h in after_remove.hits] == ["far"]


def test_scenarios_identical_renamed_independent_template_empty_syntax_self_and_version() -> None:
    tpl = [TemplateSpec(assignment_id="assignment-01", version="1", text=SIM_TEMPLATE)]
    left_tpl = SIM_TEMPLATE + "\n\nx = 1\n"
    right_tpl = SIM_TEMPLATE + "\n\nwhile True:\n    break\n"

    items = [
        sim_raw("orig", SIM_BASE, "alice"),
        sim_raw("same-code", SIM_BASE, "bob"),
        sim_raw("renamed-var", SIM_RENAMED, "carol"),
        sim_raw("indep", SIM_INDEPENDENT, "dave"),
        sim_raw("same-student-ver", SIM_FORMATTED, "alice"),
        sim_raw("tpl-left", left_tpl, "eve"),
        sim_raw("tpl-right", right_tpl, "frank"),
        sim_raw("empty-code", "", "grace"),
        sim_raw("bad-syntax", "def broken(:\n    pass\n", "heidi"),
    ]

    svc_norm, _ = _build_service(items, method="normalized", templates=tpl, exclude_template=True)
    assert svc_norm.compare_pair("orig", "same-code").score == pytest.approx(1.0)
    assert svc_norm.compare_pair("orig", "renamed-var").score == pytest.approx(1.0)

    indep_score = svc_norm.compare_pair("orig", "indep").score
    assert indep_score is not None and indep_score < 0.3

    with pytest.raises(AnalysisFailure):
        svc_norm.compare_pair("orig", "orig")

    versions = svc_norm.same_student_versions("orig")
    versions = svc_norm.same_student_versions("orig")
    assert len(versions) == 1
    assert versions[0].right_id == "same-student-ver"
    assert versions[0].score == pytest.approx(1.0)
    assert "same-student-ver" not in {h.right_id for h 
                                      in svc_norm.top_k("orig", k=10, mode="index").hits}

    svc_with_tpl, _ = _build_service(
        [sim_raw("tl", left_tpl, "s1"), sim_raw("tr", right_tpl, "s2")],
        templates=tpl,
        exclude_template=False,
        review_threshold=0.2,
    )
    svc_excl_tpl, _ = _build_service(
        [sim_raw("tl", left_tpl, "s1"), sim_raw("tr", right_tpl, "s2")],
        templates=tpl,
        exclude_template=True,
        review_threshold=0.2,
    )
    raw_tpl_score = svc_with_tpl.compare_pair("tl", "tr").score
    excl_res = svc_excl_tpl.compare_pair("tl", "tr")
    assert raw_tpl_score is not None and raw_tpl_score >= 0.2
    assert excl_res.score == pytest.approx(0.0)
    assert excl_res.review_required is False

    empty_pair = svc_norm.compare_pair("empty-code", "bad-syntax")
    assert empty_pair.score is None
    assert empty_pair.status == "insufficient_data"
    assert svc_norm.top_k("bad-syntax", k=5, mode="index").status == "insufficient_data"


def test_direct_index_upsert_and_version_invariant() -> None:
    cfg = SimilarityConfig(method="normalized")
    idx = InvertedSimilarityIndex(cfg.config_hash)
    doc_a = extract_features(parse_submission(sim_raw("a", SIM_BASE, "st-a")), cfg)
    doc_b = extract_features(parse_submission(sim_raw("b", SIM_RENAMED, "st-b")), cfg)

    assert idx.upsert(doc_a) == "added"
    assert idx.upsert(doc_a) == "unchanged"
    assert idx.upsert(doc_b) == "added"
    assert len(idx) == 2
    assert "b" in idx.candidates(doc_a)