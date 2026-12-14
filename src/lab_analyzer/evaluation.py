"""
Оценка качества сравнения кода на разбиении tune/eval с защитой от утечки семейств,
учётом воздержаний (score is None) и разбором ошибок
"""

import hashlib
import json
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from lab_analyzer.config import SimilarityConfig
from lab_analyzer.models import Submission
from lab_analyzer.parsing import decode_json, parse_submission
from lab_analyzer.similarity_features import extract_features
from lab_analyzer.similarity_scoring import compare_documents, eligible_inter_student

Row = tuple[bool, float | None]
SplitName = Literal["tune", "eval"]
NEVER_THRESHOLD = 1.000001


class _StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class SubmissionMeta(_StrictModel):
    submission_id: str
    assignment_id: str
    family_id: str
    family_kind: str
    origin: str
    parent_id: str | None
    transformation: str | None = None
    has_template_header: bool
    split: SplitName


class LabelledPair(_StrictModel):
    left_id: str
    right_id: str
    split: SplitName
    derivation_relation: bool
    template_only: bool


def _iter_validated[M: BaseModel](path: Path, model: type[M]) -> Iterator[M]:
    with path.open(encoding="utf-8") as stream:
        for line_no, raw_line in enumerate(stream, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                payload = decode_json(line)
                yield model.model_validate(payload)
            except ValidationError as exc:
                first_msg = exc.errors()[0]["msg"] if exc.errors() else str(exc)
                raise ValueError(f"{path.name}:{line_no}: {first_msg}") from exc


def check_no_family_leakage(metadata: Iterable[SubmissionMeta]) -> None:
    """Проверяет, что каждое family_id встречается только в одном сплите (tune или eval)"""
    family_splits: dict[str, SplitName] = {}
    for item in metadata:
        prev_split = family_splits.setdefault(item.family_id, item.split)
        if prev_split != item.split:
            raise ValueError(
                f"Утечка: семейство {item.family_id!r} присутствует в обоих сплитах "
                f"({prev_split} и {item.split})"
            )


class EvaluationDataset:
    """Корпус сдач, метаданные происхождения/сплитов и разметка пар"""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.corpus_path = directory / "corpus.jsonl"
        self.meta_path = directory / "corpus_meta.jsonl"
        self.pairs_path = directory / "pairs.jsonl"

        self.submissions: dict[str, Submission] = {}
        with self.corpus_path.open(encoding="utf-8") as stream:
            for line_no, raw_line in enumerate(stream, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                sub = parse_submission(decode_json(line))
                if sub.submission_id in self.submissions:
                    raise ValueError(
                        f"{self.corpus_path.name}:{line_no}: ",
                        f"повтор submission_id {sub.submission_id!r}"
                    )
                self.submissions[sub.submission_id] = sub

        self.metadata: dict[str, SubmissionMeta] = {}
        for item in _iter_validated(self.meta_path, SubmissionMeta):
            if item.submission_id in self.metadata:
                raise ValueError(f"Повтор метаданных для {item.submission_id!r}")
            self.metadata[item.submission_id] = item

        self.pairs: list[LabelledPair] = list(_iter_validated(self.pairs_path, LabelledPair))
        self.validate()

    def validate(self) -> None:
        if set(self.metadata) != set(self.submissions):
            raise ValueError("Метаданные corpus_meta.jsonl должны быть заданы для каждой сдачи")

        for sub_id, sub in self.submissions.items():
            meta = self.metadata[sub_id]
            if sub.assignment_id != meta.assignment_id:
                raise ValueError(
                    f"Несовпадение assignment_id для {sub_id!r}: "
                    f"{sub.assignment_id!r} != {meta.assignment_id!r}"
                )

        check_no_family_leakage(self.metadata.values())

        seen_pairs: set[frozenset[str]] = set()
        for pair in self.pairs:
            pair_key = frozenset((pair.left_id, pair.right_id))
            if len(pair_key) < 2:
                raise ValueError(f"Пара содержит одинаковый submission_id: {pair.left_id!r}")
            if pair_key in seen_pairs:
                raise ValueError(f"Дублирующаяся пара: {sorted(pair_key)}")
            seen_pairs.add(pair_key)

            if pair.left_id not in self.submissions or pair.right_id not in self.submissions:
                raise ValueError(f"Пара ссылается на неизвестную сдачу: {sorted(pair_key)}")

            left_meta = self.metadata[pair.left_id]
            right_meta = self.metadata[pair.right_id]
            if not (left_meta.split == right_meta.split == pair.split):
                raise ValueError(f"Пара пересекает сплиты: {sorted(pair_key)}")

            expected_relation = left_meta.family_id == right_meta.family_id
            if pair.derivation_relation != expected_relation:
                raise ValueError(
                    f"Метка derivation_relation противоречит family_id для пары {sorted(pair_key)}"
                )

            left_sub = self.submissions[pair.left_id]
            right_sub = self.submissions[pair.right_id]
            if left_sub.assignment_id != right_sub.assignment_id:
                raise ValueError(f"Пара связывает разные задания: {sorted(pair_key)}")
            if left_sub.student_id == right_sub.student_id:
                raise ValueError(f"Пара связывает одного студента: {sorted(pair_key)}")

    def digest(self) -> str:
        hasher = hashlib.sha256()
        for path in (self.corpus_path, self.meta_path, self.pairs_path):
            hasher.update(path.read_bytes())
        return hasher.hexdigest()


def _safe_ratio(numerator: float, denominator: float) -> float | None:
    return numerator / denominator if denominator > 0 else None


def compute_metrics(rows: Sequence[Row], threshold: float) -> dict[str, Any]:
    """Считает precision/recall/F1 на определённых оценках и долю воздержаний отдельно"""
    tp = fp = fn = tn = abstained = positive_abstained = positives = 0
    for label, score in rows:
        if label:
            positives += 1
        if score is None:
            abstained += 1
            if label:
                positive_abstained += 1
        elif score >= threshold:
            if label:
                tp += 1
            else:
                fp += 1
        else:
            if label:
                fn += 1
            else:
                tn += 1

    precision = _safe_ratio(tp, tp + fp)
    recall = _safe_ratio(tp, tp + fn)
    f1 = _safe_ratio(2 * tp, 2 * tp + fp + fn)
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "abstention_rate": _safe_ratio(abstained, len(rows)),
        "positive_abstentions": positive_abstained,
        "recall_all_positives": _safe_ratio(tp, positives),
    }


def select_threshold(rows: Sequence[Row]) -> float:
    """Выбирает порог с максимумом F1; при равенстве F1 берётся больший порог"""
    candidates = sorted({0.0, NEVER_THRESHOLD} | {s for _, s in rows if s is not None})
    return max(
        candidates,
        key=lambda thresh: (compute_metrics(rows, thresh)["f1"] or 0.0, thresh),
    )


def score_split(
    dataset: EvaluationDataset,
    config: SimilarityConfig,
    split: SplitName,
) -> list[tuple[LabelledPair, float | None]]:
    docs = {
        sub_id: extract_features(sub, config)
        for sub_id, sub in dataset.submissions.items()
    }
    scored_pairs: list[tuple[LabelledPair, float | None]] = []
    for pair in dataset.pairs:
        if pair.split != split:
            continue
        left_doc = docs[pair.left_id]
        right_doc = docs[pair.right_id]
        if not eligible_inter_student(left_doc, right_doc):
            raise ValueError(
                f"Пара {pair.left_id} / {pair.right_id} не прошла по допустимой паре"
            )
        res = compare_documents(left_doc, right_doc, config, config.config_hash)
        scored_pairs.append((pair, res.score))
    return scored_pairs


def evaluate_configuration(dataset: EvaluationDataset, config: SimilarityConfig) -> dict[str, Any]:
    """Подбирает порог на tune и один раз оценивает качество и ошибки на eval"""
    tune_scored = score_split(dataset, config, "tune")
    tune_rows: list[Row] = [(p.derivation_relation, s) for p, s in tune_scored]
    threshold = select_threshold(tune_rows)

    eval_scored = score_split(dataset, config, "eval")
    eval_rows: list[Row] = [(p.derivation_relation, s) for p, s in eval_scored]

    errors: list[dict[str, Any]] = []
    for pair, score in eval_scored:
        if score is None:
            kind = "abstain"
        else:
            predicted_positive = score >= threshold
            if predicted_positive == pair.derivation_relation:
                continue
            kind = "FP" if predicted_positive else "FN"

        left_meta = dataset.metadata[pair.left_id]
        right_meta = dataset.metadata[pair.right_id]
        errors.append(
            {
                "kind": kind,
                "left_id": pair.left_id,
                "right_id": pair.right_id,
                "score": score,
                "derivation_relation": pair.derivation_relation,
                "template_only": pair.template_only,
                "left_transformation": left_meta.transformation,
                "right_transformation": right_meta.transformation,
                "left_family_kind": left_meta.family_kind,
                "right_family_kind": right_meta.family_kind,
            }
        )

    template_only_scores = [s for p, s in eval_scored if p.template_only and s is not None]
    return {
        "config_hash": config.config_hash,
        "method": config.method,
        "exclude_template": config.exclude_template,
        "n": config.n,
        "threshold": threshold,
        "tune": compute_metrics(tune_rows, threshold),
        "eval": compute_metrics(eval_rows, threshold),
        "template_only_mean_score": _safe_ratio(
            sum(template_only_scores), len(template_only_scores)
        ),
        "errors": errors,
    }


def run_benchmark_experiment(
    dataset: EvaluationDataset,
    base_config: SimilarityConfig,
    seed: int = 42,
) -> dict[str, Any]:
    """Запускает детерминированное сравнение вариантов token/normalized и exclude_template"""
    variants: list[tuple[Literal["token", "normalized"], bool]] = [
        ("token", True),
        ("normalized", True),
        ("token", False),
        ("normalized", False),
    ]
    variant_reports = []
    for method, exclude_tpl in variants:
        cfg = base_config.model_copy(
            update={"method": method, "exclude_template": exclude_tpl}
        )
        variant_reports.append(evaluate_configuration(dataset, cfg))

    return {
        "dataset_sha256": dataset.digest(),
        "seed": seed,
        "submissions": len(dataset.submissions),
        "pairs": {
            "tune": sum(1 for p in dataset.pairs if p.split == "tune"),
            "eval": sum(1 for p in dataset.pairs if p.split == "eval"),
        },
        "template_only_pairs": sum(1 for p in dataset.pairs if p.template_only),
        "variants": variant_reports,
    }


def write_report(report: dict[str, Any], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")