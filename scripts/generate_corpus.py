"""
Детерминированная сборка учебного корпуса сходства и конфигурации
"""

import argparse
import io
import json
import random
import tokenize
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path
from typing import Any

DEFAULT_SEED = 42
DEFAULT_OUT = Path(__file__).resolve().parent.parent / "data"
DEFAULT_REVIEW_THRESHOLD: float | None = 0.3

TEMPLATES: dict[str, str] = {
    "assignment-01": "from typing import Iterable\n",
    "assignment-02": "from typing import Sequence\n",
}

SIGNATURES: dict[str, str] = {
    "assignment-01": "\ndef solve(values: Iterable[int]) -> int:\n",
    "assignment-02": "\ndef solve(items: Sequence[int]) -> int:\n",
}

ROOTS: dict[str, tuple[str, str]] = {
    "loop": (
        "",
        "    total = 0\n"
        "    for value in values:\n"
        "        if value >= 0:\n"
        "            total += value * value\n"
        "    return total\n",
    ),
    "comprehension": (
        "",
        "    return sum(v * v for v in values if v >= 0)\n",
    ),
    "filtermap": (
        "",
        "    positive = filter(lambda x: x >= 0, values)\n"
        "    return sum(map(lambda x: x * x, positive))\n",
    ),
    "reduce": (
        "from functools import reduce\n",
        "    return reduce(lambda acc, x: acc + x * x if x >= 0 else acc, values, 0)\n",
    ),
    "list_acc": (
        "",
        "    squares = []\n"
        "    for number in values:\n"
        "        if number < 0:\n"
        "            continue\n"
        "        squares.append(number ** 2)\n"
        "    return sum(squares)\n",
    ),
    "recursion": (
        "",
        "    seq = list(values)\n"
        "    if not seq:\n"
        "        return 0\n"
        "    head, tail = seq[0], seq[1:]\n"
        "    rest = solve(tail)\n"
        "    return rest + head * head if head >= 0 else rest\n",
    ),
    "helper": (
        "",
        "    def square(x: int) -> int:\n"
        "        return x * x\n\n"
        "    result = 0\n"
        "    for item in values:\n"
        "        if item >= 0:\n"
        "            result = result + square(item)\n"
        "    return result\n",
    ),
    "while_loop": (
        "",
        "    iterator = iter(values)\n"
        "    acc = 0\n"
        "    while True:\n"
        "        try:\n"
        "            current = next(iterator)\n"
        "        except StopIteration:\n"
        "            break\n"
        "        if current >= 0:\n"
        "            acc += current * current\n"
        "    return acc\n",
    ),
    "index_loop": (
        "",
        "    arr = list(values)\n"
        "    answer = 0\n"
        "    for i in range(len(arr)):\n"
        "        if arr[i] >= 0:\n"
        "            answer += arr[i] * arr[i]\n"
        "    return answer\n",
    ),
    "enumerate_loop": (
        "",
        "    total = 0\n"
        "    for _, value in enumerate(values):\n"
        "        if value >= 0:\n"
        "            total += value ** 2\n"
        "    return total\n",
    ),
    "try_continue": (
        "",
        "    accumulator = 0\n"
        "    for element in values:\n"
        "        if element < 0:\n"
        "            continue\n"
        "        accumulator += element ** 2\n"
        "    return accumulator\n",
    ),
}

RESTRUCTURED: dict[str, str] = {
    "reduce": (
        "    total = 0\n"
        "    for item in values:\n"
        "        if item >= 0:\n"
        "            total = total + item * item\n"
        "    return total\n"
    ),
    "list_acc": "    return sum(n ** 2 for n in values if n >= 0)\n",
}

TEMPLATE_ONLY_BODIES: list[str] = [
    "    return sum(x ** 2 for x in values if x >= 0)\n",
    "    return sum(max(n, 0) ** 2 for n in values)\n",
    "    return sum(pow(item, 2) for item in values if item > -1)\n",
    "    squares = [i * i for i in values if i >= 0]\n    return sum(squares)\n",
    "    return sum(map(lambda q: q * q, (z for z in values if z >= 0)))\n",
    "    return sum(value ** 2 for value in values if value >= 0)\n",
]

ASSIGNMENT2_BODY = (
    "    best = items[0]\n"
    "    for item in items:\n"
    "        if item > best:\n"
    "            best = item\n"
    "    return best\n"
)


def compose_code(template: str, signature: str, prelude: str, body: str) -> str:
    return template + prelude + signature + body


def rename_identifiers(source: str, mapping: dict[str, str]) -> str:
    """Переименовывает только совпадающие NAME-токены без изменения других строк"""
    lines = source.splitlines(keepends=True)
    edits: list[tuple[int, int, int, str]] = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.NAME and token.string in mapping:
            edits.append((token.start[0] - 1, token.start[1], token.end[1], mapping[token.string]))
    for line_idx, start, end, new_name in sorted(edits, reverse=True):
        line = lines[line_idx]
        lines[line_idx] = line[:start] + new_name + line[end:]
    return "".join(lines)


def reformat_code(source: str) -> str:
    """Меняет оформление и добавляет комментарии"""
    out = ["# решение студента"]
    for line in source.splitlines():
        stripped = line.lstrip(" ")
        indent = (len(line) - len(stripped)) // 2
        shifted = (" " * indent) + stripped
        out.append(f"{shifted}  # шаг" if shifted.rstrip().endswith(":") else shifted)
    return "\n".join(out) + "\n"


def add_comments(source: str) -> str:
    return "# проверено вручную\n" + source.replace("    return", "    # итог\n    return", 1)


def change_literal(source: str) -> str:
    return source.replace(">= 0", "> 0", 1)


def extra_statements(source: str) -> str:
    return source + "\n\ndef debug_preview(values):\n    print(list(values))\n"


def break_syntax(source: str) -> str:
    """Вносит синтаксическую ошибку в конец кода"""
    lines = source.rstrip("\n").split("\n")
    return "\n".join([*lines[:-1], f"{lines[-1]} +"]) + "\n"


@dataclass(slots=True)
class DraftSubmission:
    key: str
    student_id: str
    assignment_id: str
    family_id: str
    family_kind: str
    origin: str
    parent_key: str | None
    transformation: str | None
    code: str
    text: str


@dataclass(slots=True)
class GeneratedCorpus:
    submissions: list[dict[str, Any]] = field(default_factory=list)
    meta: list[dict[str, Any]] = field(default_factory=list)
    pairs: list[dict[str, Any]] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)


def _make_renamer(mapping: dict[str, str]) -> Callable[[str], str]:
    return lambda src: rename_identifiers(src, mapping)


def _build_drafts() -> list[DraftSubmission]:
    drafts: list[DraftSubmission] = []
    student_counter = 0

    def next_student() -> str:
        nonlocal student_counter
        student_counter += 1
        return f"student-{student_counter:03d}"

    def add_draft(
        family_id: str,
        family_kind: str,
        assignment_id: str,
        code: str,
        text: str,
        *,
        origin: str = "original",
        parent: DraftSubmission | None = None,
        transformation: str | None = None,
        same_student: bool = False,
    ) -> DraftSubmission:
        seq = sum(1 for item in drafts if item.family_id == family_id)
        owner = parent.student_id if (same_student and parent is not None) else next_student()
        draft = DraftSubmission(
            key=f"{family_id}/{seq}",
            student_id=owner,
            assignment_id=assignment_id,
            family_id=family_id,
            family_kind=family_kind,
            origin=origin,
            parent_key=None if parent is None else parent.key,
            transformation=transformation,
            code=code,
            text=text,
        )
        drafts.append(draft)
        return draft

    def add_family(
        family_id: str, 
        root_name: str, 
        ops: list[tuple[str, Callable[[str], str]]]
    ) -> DraftSubmission:
        prelude, body = ROOTS[root_name]
        base = compose_code(TEMPLATES["assignment-01"], SIGNATURES["assignment-01"], prelude, body)
        summary = f"Решение в стиле «{root_name}»: сумма квадратов неотрицательных чисел."
        root = add_draft(family_id, "regular", "assignment-01", base, summary)
        for label, op in ops:
            if label == "restructure":
                code = compose_code(
                    TEMPLATES["assignment-01"],
                    SIGNATURES["assignment-01"],
                    "",
                    RESTRUCTURED[root_name],
                )
            else:
                code = op(base)
            add_draft(
                family_id,
                "regular",
                "assignment-01",
                code,
                summary,
                origin="derived",
                parent=root,
                transformation=label,
            )
        return root

    fam_01_root = add_family(
        "fam-01",
        "loop",
        [
            ("exact_copy", lambda s: s),
            ("reformat", reformat_code),
            ("rename", _make_renamer({"total": "summa", "value": "v", "values": "nums"})),
        ],
    )
    add_family(
        "fam-02",
        "comprehension",
        [
            ("rename", _make_renamer({"v": "n", "values": "xs"})),
            ("reformat", reformat_code),
        ],
    )
    add_family(
        "fam-03",
        "filtermap",
        [
            ("rename", _make_renamer({"x": "t", "positive": "valid"})),
            ("add_comments", add_comments),
        ],
    )
    add_family(
        "fam-04",
        "reduce",
        [
            ("rename", _make_renamer({"acc": "s", "x": "e"})),
            ("restructure", lambda s: s),
        ],
    )
    add_family(
        "fam-05",
        "list_acc",
        [
            ("rename", _make_renamer({"squares": "sq", "number": "num"})),
            ("restructure", lambda s: s),
        ],
    )
    add_family(
        "fam-06",
        "recursion",
        [
            ("reformat", reformat_code),
            ("rename", _make_renamer({"seq": "data", "head": "first", "tail": "rest"})),
        ],
    )
    add_family(
        "fam-07",
        "helper",
        [
            ("rename", _make_renamer({"square": "sq", "result": "acc", "item": "it"})),
            ("change_literal", change_literal),
        ],
    )
    add_family(
        "fam-08", 
        "while_loop", 
        [("exact_copy", lambda s: s), ("break_syntax", break_syntax)],
    )
    add_family(
        "fam-09",
        "index_loop",
        [
            ("rename", 
             _make_renamer({"arr": "items_arr", "answer": "out", "i": "idx"})),
            ("extra_statements", extra_statements),
        ],
    )
    add_family(
        "fam-10", 
        "try_continue", 
        [("rename", _make_renamer({"accumulator": "ac", "element": "el"}))],
    )
    add_family("fam-11", "enumerate_loop", [("break_syntax", break_syntax)])

    # Повторная версия того же студента
    add_draft(
        "fam-01",
        "regular",
        "assignment-01",
        reformat_code(fam_01_root.code),
        "Повторная версия работы того же студента.",
        origin="derived",
        parent=fam_01_root,
        transformation="new_version_same_student",
        same_student=True,
    )

    # Независимые решения поверх разрешённого шаблона
    for idx, body in enumerate(TEMPLATE_ONLY_BODIES, start=1):
        add_draft(
            f"tpl-{idx:02d}",
            "template",
            "assignment-01",
            compose_code(TEMPLATES["assignment-01"], SIGNATURES["assignment-01"], "", body),
            "Независимое решение поверх разрешённого шаблона.",
        )

    # Стандартная однострочная конструкция
    add_draft(
        "std-01",
        "standard",
        "assignment-01",
        compose_code(
            TEMPLATES["assignment-01"], 
            SIGNATURES["assignment-01"], 
            "", 
            ROOTS["comprehension"][1],
        ),
        "Стандартная однострочная конструкция.",
    )

    # Пустые и неинформативные по коду сдачи
    add_draft("empty-01", "empty", "assignment-01", "", "Пустой код: только текстовое пояснение.")
    add_draft(
        "empty-02", 
        "empty", 
        "assignment-01", 
        "# TODO: реализовать решение\n", 
        "Только комментарий.",
    )
    add_draft("empty-03", "empty", "assignment-01", "\n\n", "Только переводы строк.")
    add_draft(
        "empty-04", 
        "empty", 
        "assignment-01", 
        '"""Заготовка docstring"""\n', 
        "Только docstring.",
    )

    # Другое задание (assignment-02): должно отсекаться фильтром по assignment_id
    a2_root = add_draft(
        "a2-01",
        "regular",
        "assignment-02",
        compose_code(TEMPLATES["assignment-02"], SIGNATURES["assignment-02"], "", ASSIGNMENT2_BODY),
        "Поиск максимума в списке (другое задание).",
    )
    add_draft(
        "a2-01",
        "regular",
        "assignment-02",
        a2_root.code,
        "Точная копия в рамках второго задания.",
        origin="derived",
        parent=a2_root,
        transformation="exact_copy",
    )
    add_draft(
        "a2-02",
        "other-task",
        "assignment-02",
        fam_01_root.code,
        "Код из другого задания для проверки фильтра assignment_id.",
    )
    return drafts


def _split_groups() -> dict[str, list[tuple[str, ...]]]:
    regular_units: list[tuple[str, ...]] = [("fam-02", "std-01")]
    regular_units += [(f"fam-{i:02d}",) for i in (1, 3, 4, 5, 6, 7, 9, 10)]
    return {
        "regular": regular_units,
        "syntax_error": [("fam-08",), ("fam-11",)],
        "template": [(f"tpl-{i:02d}",) for i in range(1, 7)],
        "empty": [("empty-01", "empty-02"), ("empty-03", "empty-04")],
        "other_assignment": [("a2-01", "a2-02")],
    }


def _assign_splits(groups: dict[str, list[tuple[str, ...]]], seed: int) -> dict[str, str]:
    rng = random.Random(seed)
    family_to_split: dict[str, str] = {}
    for group_name in sorted(groups):
        units = sorted(groups[group_name])
        rng.shuffle(units)
        split_point = len(units) // 2
        for idx, unit in enumerate(units):
            part = "tune" if idx < split_point else "eval"
            for family_id in unit:
                family_to_split[family_id] = part
    return family_to_split


def build_corpus(seed: int = DEFAULT_SEED) -> GeneratedCorpus:
    drafts = _build_drafts()
    rng = random.Random(seed)
    order = list(range(len(drafts)))
    rng.shuffle(order)

    submission_ids = {drafts[idx].key: f"sim-{seq:03d}" for seq, idx in enumerate(order, start=1)}
    family_splits = _assign_splits(_split_groups(), seed)

    result = GeneratedCorpus()
    base_time = datetime(2026, 10, 1, 9, 0, tzinfo=timezone(timedelta(hours=3)))

    for seq, idx in enumerate(order):
        draft = drafts[idx]
        sub_id = submission_ids[draft.key]
        split_name = family_splits[draft.family_id]
        has_template = draft.assignment_id in TEMPLATES and draft.family_kind != "other-task"

        result.submissions.append(
            {
                "schema_version": 1,
                "submission_id": sub_id,
                "student_id": draft.student_id,
                "assignment_id": draft.assignment_id,
                "submitted_at": (base_time + timedelta(minutes=15 * seq)).isoformat(),
                "text": draft.text,
                "code": draft.code,
                "template_id": "template-01" if draft.assignment_id == "assignment-01" 
                    else "template-02",
                "ai_declaration": {
                    "used": False,
                    "tool": None,
                    "purpose": None,
                    "verified_by_student": True,
                },
            }
        )
        result.meta.append(
            {
                "submission_id": sub_id,
                "assignment_id": draft.assignment_id,
                "family_id": draft.family_id,
                "family_kind": draft.family_kind,
                "origin": draft.origin,
                "parent_id": None if draft.parent_key is None else submission_ids[draft.parent_key],
                "transformation": draft.transformation,
                "has_template_header": has_template,
                "split": split_name,
            }
        )

    meta_by_id = {row["submission_id"]: row for row in result.meta}
    student_by_id = {row["submission_id"]: row["student_id"] for row in result.submissions}

    for part in ("tune", "eval"):
        part_ids = sorted(sid for sid, meta in meta_by_id.items() if meta["split"] == part)
        for left_id, right_id in combinations(part_ids, 2):
            left_meta = meta_by_id[left_id]
            right_meta = meta_by_id[right_id]
            if (
                left_meta["assignment_id"] != right_meta["assignment_id"]
                or student_by_id[left_id] == student_by_id[right_id]
            ):
                continue
            same_family = left_meta["family_id"] == right_meta["family_id"]
            is_template_only = (
                not same_family
                and left_meta["family_kind"] == "template"
                and right_meta["family_kind"] == "template"
            )
            result.pairs.append(
                {
                    "left_id": left_id,
                    "right_id": right_id,
                    "split": part,
                    "derivation_relation": same_family,
                    "template_only": is_template_only,
                }
            )

    result.config = {
        "config_version": "1",
        "n": 3,
        "exclude_template": True,
        "review_threshold": DEFAULT_REVIEW_THRESHOLD,
        "evidence_limit": 3,
        "templates": [
            {
                "assignment_id": aid,
                "version": "1",
                "text": tpl,
            }
            for aid, tpl in TEMPLATES.items()
        ],
    }

    _validate_invariants(result)
    return result


def _validate_invariants(corpus: GeneratedCorpus) -> None:
    if len(corpus.submissions) < 30:
        raise ValueError(f"Ожидалось минимум 30 сдач, получено {len(corpus.submissions)}")
    if len(corpus.pairs) < 40:
        raise ValueError(f"Ожидалось минимум 40 пар, получено {len(corpus.pairs)}")

    sub_ids = [row["submission_id"] for row in corpus.submissions]
    if len(sub_ids) != len(set(sub_ids)):
        raise ValueError("Обнаружены дублирующиеся submission_id")

    meta_ids = [row["submission_id"] for row in corpus.meta]
    if len(meta_ids) != len(set(meta_ids)) or set(meta_ids) != set(sub_ids):
        raise ValueError("corpus_meta должен соответствовать набору submission_id без дублей")

    families_by_split: dict[str, set[str]] = {"tune": set(), "eval": set()}
    for row in corpus.meta:
        split_name = row["split"]
        if split_name not in families_by_split:
            raise ValueError(f"Неизвестный split в метаданных: {split_name!r}")
        families_by_split[split_name].add(row["family_id"])

    overlap = families_by_split["tune"] & families_by_split["eval"]
    if overlap:
        raise ValueError(f"Утечка семейств между tune и eval: {sorted(overlap)}")

    template_only_count = sum(1 for pair in corpus.pairs if pair["template_only"])
    if template_only_count < 5:
        raise ValueError(f"Ожидалось минимум 5 пар template_only, получено {template_only_count}")


def _dump_jsonl(rows: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def write_outputs(out_dir: Path, corpus: GeneratedCorpus) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "corpus.jsonl").write_text(_dump_jsonl(corpus.submissions), encoding="utf-8")
    (out_dir / "corpus_meta.jsonl").write_text(_dump_jsonl(corpus.meta), encoding="utf-8")
    (out_dir / "pairs.jsonl").write_text(_dump_jsonl(corpus.pairs), encoding="utf-8")
    (out_dir / "config.json").write_text(
        json.dumps(corpus.config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Генерация учебного корпуса и конфига")
    parser.add_argument(
        "--out", 
        type=Path, 
        default=DEFAULT_OUT, 
        help="Каталог для сохранения файлов",
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="Seed генератора")
    args = parser.parse_args(argv)

    corpus = build_corpus(seed=args.seed)
    write_outputs(args.out, corpus)

    positives = sum(1 for p in corpus.pairs if p["derivation_relation"])
    template_only = sum(1 for p in corpus.pairs if p["template_only"])
    print(
        f"Сформировано в {args.out}: сдач={len(corpus.submissions)}, "
        f"пар={len(corpus.pairs)} (positives={positives}, template_only={template_only})"
    )


if __name__ == "__main__":
    main()