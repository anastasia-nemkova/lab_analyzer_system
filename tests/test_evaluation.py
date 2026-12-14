"""Тесты EvaluationDataset, защиты от утечки семейств, метрик и отчёта экспериментов"""

import json
import shutil
from pathlib import Path

import pytest

from lab_analyzer.config import SimilarityConfig
from lab_analyzer.evaluation import (
    EvaluationDataset,
    SubmissionMeta,
    check_no_family_leakage,
    compute_metrics,
    evaluate_configuration,
    run_benchmark_experiment,
    select_threshold,
)
from tests.cases import (
    SIM_BASE,
    SIM_INDEPENDENT,
    SIM_RENAMED,
    SIM_TEMPLATE,
    sim_raw,
)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"


def _make_meta(
    submission_id: str,
    family_id: str,
    split: str,
    *,
    assignment_id: str = "assignment-01",
    family_kind: str = "original",
    origin: str = "seed",
    parent_id: str | None = None,
    transformation: str = "none",
    has_template_header: bool = False,
) -> dict[str, object]:
    return {
        "submission_id": submission_id,
        "assignment_id": assignment_id,
        "family_id": family_id,
        "family_kind": family_kind,
        "origin": origin,
        "parent_id": parent_id,
        "transformation": transformation,
        "has_template_header": has_template_header,
        "split": split,
    }


def _build_custom_dataset(base_dir: Path) -> Path:
    """Создаёт датасет с разными сценариями"""
    base_dir.mkdir(parents=True, exist_ok=True)
    tpl_header = SIM_TEMPLATE + "\n"
    submissions = [
        sim_raw("t-1", tpl_header + SIM_BASE, "st-t1", assignment_id="assignment-01"),
        sim_raw("t-2", tpl_header + SIM_RENAMED, "st-t2", assignment_id="assignment-01"),
        sim_raw("t-3", tpl_header + SIM_INDEPENDENT, "st-t3", assignment_id="assignment-01"),
        sim_raw("t-4", tpl_header + "\n", "st-t4", assignment_id="assignment-01"),
        sim_raw("e-1", tpl_header + SIM_BASE, "st-e1", assignment_id="assignment-01"),
        sim_raw("e-2", tpl_header + SIM_BASE, "st-e2", assignment_id="assignment-01"),
        sim_raw("e-3", tpl_header + SIM_INDEPENDENT, "st-e3", assignment_id="assignment-01"),
        sim_raw("e-4", "def broken(:\n", "st-e4", assignment_id="assignment-01"),
    ]
    meta = [
        _make_meta(
            "t-1", 
            "fam-tune-a", 
            "tune", 
            family_kind="original", 
            transformation="none", 
            has_template_header=True
        ),
        _make_meta(
            "t-2", 
            "fam-tune-a", 
            "tune", 
            family_kind="variant", 
            origin="derived", 
            parent_id="t-1", 
            transformation="rename", 
            has_template_header=True
        ),
        _make_meta(
            "t-3", 
            "fam-tune-b", 
            "tune", 
            family_kind="original", 
            transformation="none",
            has_template_header=True
        ),
        _make_meta(
            "t-4", 
            "fam-tune-c", 
            "tune", 
            family_kind="original", 
            transformation="empty", 
            has_template_header=True
        ),
        _make_meta(
            "e-1", 
            "fam-eval-a", 
            "eval", 
            family_kind="original", 
            transformation="none", 
            has_template_header=True
        ),
        _make_meta(
            "e-2", 
            "fam-eval-a", 
            "eval", 
            family_kind="variant",
            origin="derived", 
            parent_id="e-1", 
            transformation="exact_copy", 
            has_template_header=True
        ),
        _make_meta(
            "e-3", 
            "fam-eval-b", 
            "eval", 
            family_kind="original", 
            transformation="none", 
            has_template_header=True
        ),
        _make_meta(
            "e-4", 
            "fam-eval-c", 
            "eval", 
            family_kind="original", 
            transformation="syntax_error", 
            has_template_header=False
        ),
    ]
    pairs = [
        {
            "left_id": 
            "t-1", 
            "right_id": 
            "t-2", 
            "split": "tune", 
            "derivation_relation": True, 
            "template_only": False
        },
        {
            "left_id": 
            "t-1", 
            "right_id": 
            "t-3", 
            "split": 
            "tune", 
            "derivation_relation": False, 
            "template_only": False
        },
        {
            "left_id": "t-2",
            "right_id": "t-3",
            "split": "tune",
            "derivation_relation": False,
            "template_only": False
        },
        {
            "left_id": "t-1",
            "right_id": "t-4",
            "split": "tune",
            "derivation_relation": False,
            "template_only": False
        },
        {
            "left_id": "e-1",
            "right_id": "e-2",
            "split": "eval",
            "derivation_relation": True, 
            "template_only": False}
        ,
        {
            "left_id": "e-1",
            "right_id": "e-3",
            "split": "eval",
            "derivation_relation": False,
            "template_only": False
        },
        {
            "left_id": "e-1",
            "right_id": "e-4",
            "split": "eval",
            "derivation_relation": False,
            "template_only": False
        },
    ]

    (base_dir / "corpus.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in submissions),
        encoding="utf-8",
    )
    (base_dir / "corpus_meta.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in meta),
        encoding="utf-8",
    )
    (base_dir / "pairs.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in pairs),
        encoding="utf-8",
    )
    return base_dir


def test_no_family_leakage_across_splits_and_detection() -> None:
    if (DATA_DIR / "corpus.jsonl").exists() and (DATA_DIR / "corpus_meta.jsonl").exists():
        ds = EvaluationDataset(DATA_DIR)
        tune_families = {m.family_id for m in ds.metadata.values() if m.split == "tune"}
        eval_families = {m.family_id for m in ds.metadata.values() if m.split == "eval"}
        assert tune_families and eval_families
        assert not (tune_families & eval_families)

    leaked_a = SubmissionMeta.model_validate(_make_meta("1", "fam-1", "tune"))
    leaked_b = SubmissionMeta.model_validate(_make_meta("2", "fam-1", "eval"))
    with pytest.raises(ValueError, match="Утечка"):
        check_no_family_leakage([leaked_a, leaked_b])


def test_dataset_rejects_leaked_family_and_bad_label(tmp_path: Path) -> None:
    ds_dir = _build_custom_dataset(tmp_path / "good")
    EvaluationDataset(ds_dir)

    leaked_dir = tmp_path / "leaked"
    shutil.copytree(ds_dir, leaked_dir)
    meta_lines = [json.loads(line) for line 
                  in (leaked_dir / "corpus_meta.jsonl").read_text(encoding="utf-8").splitlines()]
    for row in meta_lines:
        if row["submission_id"] == "e-1":
            row["family_id"] = "fam-tune-a"
    (leaked_dir / "corpus_meta.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in meta_lines),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Утечка"):
        EvaluationDataset(leaked_dir)

    bad_pair_dir = tmp_path / "bad_pair"
    shutil.copytree(ds_dir, bad_pair_dir)
    pair_lines = [json.loads(line) for line 
                  in (bad_pair_dir / "pairs.jsonl").read_text(encoding="utf-8").splitlines()]
    pair_lines[0]["derivation_relation"] = not pair_lines[0]["derivation_relation"]
    (bad_pair_dir / "pairs.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in pair_lines),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="derivation_relation"):
        EvaluationDataset(bad_pair_dir)


def test_metrics_abstentions_zero_division_and_threshold_tie_breaking() -> None:
    m = compute_metrics([(True, None), (True, 0.9), (False, 0.1)], threshold=0.5)
    assert m["recall"] == pytest.approx(1.0)
    assert m["recall_all_positives"] == pytest.approx(0.5)
    assert m["abstention_rate"] == pytest.approx(1.0 / 3.0)
    assert compute_metrics([(False, 0.2)], threshold=0.5)["precision"] is None

    assert select_threshold([(True, 0.9), (True, 0.8), (False, 0.2)]) == pytest.approx(0.8)


def test_evaluate_configuration_and_reproducible_experiment(tmp_path: Path) -> None:
    ds = EvaluationDataset(_build_custom_dataset(tmp_path / "ds"))
    cfg = SimilarityConfig(method="normalized", exclude_template=True)

    eval_out = evaluate_configuration(ds, cfg)
    assert "tune" in eval_out and "eval" in eval_out
    assert eval_out["eval"]["abstention_rate"] is not None
    assert eval_out["eval"]["abstention_rate"] > 0.0
    assert any(err["kind"] == "abstain" for err in eval_out["errors"])

    exp_a = run_benchmark_experiment(ds, cfg)
    exp_b = run_benchmark_experiment(ds, cfg)
    assert exp_a == exp_b
    assert len(exp_a["variants"]) == 4