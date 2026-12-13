"""Признаки, Jaccard, шаблоны, evidence"""

import random
from typing import Any

import pytest

from lab_analyzer.config import SimilarityConfig, TemplateSpec, parse_similarity_config
from lab_analyzer.errors import AnalysisFailure, ConfigError
from lab_analyzer.parsing import parse_submission
from lab_analyzer.similarity_features import (
    InvalidSource,
    extract_features,
    find_template_spans,
    ngrams,
    source_tokens,
)
from lab_analyzer.similarity_scoring import jaccard
from tests.cases import (
    SIM_BASE,
    SIM_FORMATTED,
    SIM_INDEPENDENT,
    SIM_RENAMED,
    SIM_TEMPLATE,
    sim_raw,
)
from tests.conftest import make_baseline_service


def _score(left: str, right: str, **config: Any) -> float | None:
    service, _ = make_baseline_service(
        [sim_raw("a", left, "st-a"), sim_raw("b", right, "st-b")],
        **config,
    )
    return service.compare_pair("a", "b").score


def test_exact_copy_and_formatting_give_one() -> None:
    assert _score(SIM_BASE, SIM_BASE) == pytest.approx(1.0)
    assert _score(SIM_BASE, SIM_FORMATTED) == pytest.approx(1.0)


def test_renaming_depends_on_method() -> None:
    token_score = _score(SIM_BASE, SIM_RENAMED, method="token")
    assert token_score is not None and token_score < 0.5
    assert _score(SIM_BASE, SIM_RENAMED, method="normalized") == pytest.approx(1.0)


def test_independent_solution_scores_lower() -> None:
    value = _score(SIM_BASE, SIM_INDEPENDENT)
    assert value is not None and value < 0.3


def test_changed_operator_keeps_high_score() -> None:
    value = _score(SIM_BASE, SIM_BASE.replace("value >= 0", "value <= 0"))
    assert value is not None and 0.7 < value < 1.0


def test_identical_standard_solutions_score_one() -> None:
    code = "def solve(x):\n    return x > 0\n"
    assert _score(code, code) == pytest.approx(1.0)


def test_both_empty_is_undefined_and_one_empty_is_zero() -> None:
    service, _ = make_baseline_service(
        [
            sim_raw("a", "", "st-a"),
            sim_raw("b", "# только комментарий\n", "st-b"),
            sim_raw("c", SIM_BASE, "st-c"),
        ]
    )
    empty = service.compare_pair("a", "b")
    assert empty.score is None and empty.status == "insufficient_data"
    assert empty.review_required is False
    assert service.compare_pair("a", "c").score == pytest.approx(0.0)


@pytest.mark.parametrize("code", ["def solve(:\n", "x = 'открыто\n", "x = 1\x00\n"])
def test_invalid_source_gives_explicit_refusal(code: str) -> None:
    service, _ = make_baseline_service(
        [sim_raw("a", code, "st-a"), sim_raw("b", SIM_BASE, "st-b")]
    )
    result = service.compare_pair("a", "b")
    assert result.score is None and result.reason == "a: syntax_error"
    assert service.top_k("a").status == "insufficient_data"
    assert service.top_k("b").hits == ()


def test_too_large_source_is_refused() -> None:
    service, _ = make_baseline_service(
        [sim_raw("a", SIM_BASE, "st-a"), sim_raw("b", SIM_BASE, "st-b")],
        max_source_chars=10,
    )
    assert service.compare_pair("a", "b").reason == "a: too_large"


def test_code_is_not_executed() -> None:
    assert _score("raise SystemExit(1)\n", "raise SystemExit(1)\n") == pytest.approx(1.0)


def test_comparison_with_itself_is_rejected() -> None:
    service, _ = make_baseline_service([sim_raw("a", SIM_BASE, "st-a")])
    with pytest.raises(AnalysisFailure):
        service.compare_pair("a", "a")


def test_jaccard_properties_on_random_sets() -> None:
    rng = random.Random(42)
    for _ in range(300):
        a = {str(i) for i in rng.sample(range(20), rng.randrange(21))}
        b = {str(i) for i in rng.sample(range(20), rng.randrange(21))}
        value = jaccard(a, b)
        assert value == jaccard(b, a)
        assert value is None or 0.0 <= value <= 1.0
    assert jaccard(set(), set()) is None
    assert jaccard(set(), {"1"}) == pytest.approx(0.0)


def test_ngram_windows_and_bad_n() -> None:
    tokens = source_tokens("a = b + c\n")
    assert len(list(ngrams(tokens, 3))) == len(tokens) - 2
    assert list(ngrams(tokens[:2], 3)) == []
    with pytest.raises(ValueError):
        list(ngrams(tokens, 0))
    with pytest.raises(InvalidSource):
        source_tokens("if True\n")


def test_normalized_keeps_keywords_and_builtins() -> None:
    values = " ".join(
        t.value for t in source_tokens("for i in range(n): len(i)\n", "normalized")
    )
    assert "range" in values and "len" in values and "for" in values
    assert "\x1fn " not in values


def test_config_is_strict_and_hash_follows_changes() -> None:
    base = SimilarityConfig()
    assert base.config_hash != SimilarityConfig(n=4).config_hash
    tpl_a = [TemplateSpec(assignment_id="a", version="1", text="x\n")]
    assert base.config_hash != SimilarityConfig(templates=tpl_a).config_hash
    assert base.model_copy(update={"n": 4}).config_hash == SimilarityConfig(n=4).config_hash
    with pytest.raises(ConfigError) as caught:
        parse_similarity_config({"n": 0})
    assert caught.value.field == "n"
    with pytest.raises(ConfigError):
        parse_similarity_config({"unknown": 1})


def test_template_excluded_without_bridging_and_not_turned_into_accusation() -> None:
    tpl_specs = [TemplateSpec(assignment_id="assignment-01", version="1", text=SIM_TEMPLATE)]
    left = SIM_TEMPLATE + "\n\nx = 1\n"
    right = SIM_TEMPLATE + "\n\nwhile True:\n    break\n"
    items = [sim_raw("a", left, "st-a"), sim_raw("b", right, "st-b")]

    with_template, _ = make_baseline_service(
        items, exclude_template=False, templates=tpl_specs, review_threshold=0.2
    )
    without_template, _ = make_baseline_service(
        items, exclude_template=True, templates=tpl_specs, review_threshold=0.2
    )
    before = with_template.compare_pair("a", "b")
    after = without_template.compare_pair("a", "b")
    assert before.score is not None and before.score >= 0.2
    assert after.score == pytest.approx(0.0)
    assert not after.review_required
    assert after.evidence == ()
    assert [(s.start_line, s.end_line) for s in after.left_template] == [(1, 2)]

    bridged_code = "left = 1\n" + SIM_TEMPLATE + "\nright = 2\n"
    spans_found = find_template_spans(bridged_code, [SIM_TEMPLATE])
    assert spans_found
    doc = extract_features(
        parse_submission(sim_raw("c", bridged_code, "st-c")),
        SimilarityConfig(exclude_template=True, templates=tpl_specs),
    )
    for span in doc.features.values():
        assert not (span.start_line <= 3 and span.end_line >= 2)
    assert any(span.start_line == 4 for span in doc.features.values())


@pytest.mark.parametrize("limit", [0, 1, 3])
def test_evidence_points_to_existing_source_lines(limit: int) -> None:
    tpl_specs = [TemplateSpec(assignment_id="assignment-01", version="1", text=SIM_TEMPLATE)]
    code = (
        SIM_TEMPLATE
        + "\n\ndef solve(v):\n    a = v + 1\n    b = a * 2\n    return b\n"
    )
    service, _ = make_baseline_service(
        [sim_raw("a", code, "st-a"), sim_raw("b", "\n\n" + code, "st-b")],
        templates=tpl_specs,
        evidence_limit=limit,
    )
    result = service.compare_pair("a", "b")
    assert len(result.evidence) <= limit
    assert bool(result.evidence) == (limit > 0)
    left_total = len(code.splitlines())
    right_total = len(("\n\n" + code).splitlines())
    for item in result.evidence:
        assert 1 <= item.left.start_line <= item.left.end_line <= left_total
        assert 1 <= item.right.start_line <= item.right.end_line <= right_total
        for span, templates in (
            (item.left, result.left_template),
            (item.right, result.right_template),
        ):
            assert all(
                span.end_line < tpl.start_line or span.start_line > tpl.end_line
                for tpl in templates
            )