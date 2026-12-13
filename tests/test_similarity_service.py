"""Top-k, повторные версии студента, кеш, потоковая загрузка и анализатор"""

import io
import json

import pytest

from lab_analyzer.analyzers import TOKEN_SIMILARITY_ANALYZER_ID, TokenSimilarityAnalyzer
from lab_analyzer.app import build_application, default_registry
from lab_analyzer.config import SimilarityConfig
from lab_analyzer.corpus_loader import stream_load_submissions
from lab_analyzer.errors import AnalysisFailure
from lab_analyzer.lru_cache import LRUCache
from lab_analyzer.reporting import validate_report
from lab_analyzer.repositories import InMemorySubmissionRepository
from lab_analyzer.services import AnalysisService, SubmissionService
from lab_analyzer.similarity_service import BaselineSimilarityService
from lab_analyzer.sources import StreamSource
from tests.cases import (
    SIM_BASE,
    SIM_FORMATTED,
    SIM_INDEPENDENT,
    SIM_RENAMED,
    sim_raw,
)
from tests.conftest import make_baseline_service

ITEMS = [
    sim_raw("q", SIM_BASE, "alice"),
    sim_raw("copy", SIM_BASE, "bob"),
    sim_raw("renamed", SIM_RENAMED, "carol"),
    sim_raw("independent", SIM_INDEPENDENT, "dave"),
    sim_raw("version", SIM_FORMATTED, "alice"),
    sim_raw("other-task", SIM_BASE, "erin", assignment_id="assignment-02"),
]


def _hit_ids(service: BaselineSimilarityService, k: int = 10) -> list[str]:
    return [h.right_id for h in service.top_k("q", k).hits]


def test_top_k_excludes_self_versions_and_other_assignment() -> None:
    service, _ = make_baseline_service(ITEMS)
    found = _hit_ids(service)
    assert found[0] == "copy"
    assert not ({"q", "version", "other-task"} & set(found))
    assert _hit_ids(service, k=1) == ["copy"]


def test_student_versions_are_reported_separately() -> None:
    service, _ = make_baseline_service(ITEMS)
    versions = service.same_student_versions("q")
    assert [(r.right_id, r.score) for r in versions] == [("version", pytest.approx(1.0))] # type: ignore[comparison-overlap]


def test_ties_are_ordered_by_id() -> None:
    service, _ = make_baseline_service(
        [
            sim_raw("q", SIM_BASE, "st-q"),
            sim_raw("b", SIM_BASE, "st-b"),
            sim_raw("a", SIM_BASE, "st-a"),
        ]
    )
    assert _hit_ids(service) == ["a", "b"]


@pytest.mark.parametrize("k", [0, -1])
def test_bad_top_k_arguments(k: int) -> None:
    service, _ = make_baseline_service(ITEMS)
    with pytest.raises(ValueError):
        service.top_k("q", k)


def test_unknown_submission() -> None:
    service, _ = make_baseline_service(ITEMS)
    with pytest.raises(AnalysisFailure):
        service.top_k("nope")
    with pytest.raises(AnalysisFailure):
        service.register_submission("nope")


def test_top_k_cache_hits_and_invalidates_on_config_change() -> None:
    repo = InMemorySubmissionRepository()
    code = "def h(x):\n    y = x + 1\n    return y * 3\n"
    for sid, st in [("s-1", "st-1"), ("s-2", "st-2")]:
        repo.add(
            __import__("lab_analyzer.parsing", fromlist=["parse_submission"]).parse_submission(
                sim_raw(sid, code, st)
            )
        )

    svc_v1 = BaselineSimilarityService(repo, SimilarityConfig(config_version="1", n=3))
    svc_v1.register_submission("s-1")
    svc_v1.register_submission("s-2")

    svc_v1.top_k("s-1", k=2)
    assert svc_v1.top_cache.misses == 1
    hits_after_first = svc_v1.top_cache.hits

    svc_v1.top_k("s-1", k=2)
    assert svc_v1.top_cache.hits == hits_after_first + 1

    pair_hits_before = svc_v1.pair_cache.hits
    svc_v1.compare_pair("s-1", "s-2")
    assert svc_v1.pair_cache.hits == pair_hits_before + 1

    svc_v2 = BaselineSimilarityService(repo, SimilarityConfig(config_version="2", n=3))
    svc_v2.register_submission("s-1")
    svc_v2.register_submission("s-2")
    svc_v2.top_k("s-1", k=2)
    assert svc_v2.top_cache.misses == 1
    assert svc_v2.top_cache.hits == 0


def test_lru_cache_is_bounded() -> None:
    cache: LRUCache[int] = LRUCache(2)
    for i in range(3):
        cache.put(i, i + 1)
    assert len(cache) == 2 and cache.get(0) is None and cache.get(2) == 3
    with pytest.raises(ValueError):
        LRUCache(0)


def test_stream_loader_partial_success() -> None:
    lines = [
        json.dumps(sim_raw("a", SIM_BASE, "st-a")),
        "{broken",
        json.dumps(sim_raw("a", SIM_BASE, "st-a")),
        json.dumps(sim_raw("a", SIM_INDEPENDENT, "st-a")),
        json.dumps(sim_raw("bad-utf", SIM_BASE, "st-bad", text="x \ud800")),
        json.dumps(sim_raw("b", SIM_BASE, "st-b")),
    ]
    repository = InMemorySubmissionRepository()
    service = BaselineSimilarityService(repository, SimilarityConfig())
    summary = stream_load_submissions(
        StreamSource(io.StringIO("\n".join(lines) + "\n")),
        SubmissionService(repository),
        service,
    )
    assert summary.loaded == ["a", "b"] and summary.duplicate == ["a"]
    assert [(e["line_no"], e["code"]) for e in summary.errors] == [
        (2, "invalid_json"),
        (4, "conflict"),
        (5, "schema_error"),
    ]


def test_analyzer_connected_via_registration() -> None:
    app = build_application(similarity_config=SimilarityConfig(method="normalized"))
    for item in ITEMS[:3]:
        accepted = app.submission_service.accept(item)
        if accepted.status == "accepted":
            app.similarity_service.register_submission(accepted.submission_id)

    custom_registry = default_registry()
    custom_registry.register(
        TOKEN_SIMILARITY_ANALYZER_ID,
        lambda: TokenSimilarityAnalyzer(app.similarity_service),
    )
    runner = AnalysisService(app.repository, custom_registry)
    report = runner.run("q", TOKEN_SIMILARITY_ANALYZER_ID, app.context)

    stored = app.repository.get("q")
    assert stored is not None
    validate_report(report, stored, app.context)
    assert report.findings[0].score == pytest.approx(1.0)
    assert report.analyzer_version.endswith(app.similarity_service.config_hash[:12])