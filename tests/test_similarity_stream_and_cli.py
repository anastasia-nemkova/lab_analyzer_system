"""Тесты команды compare в CLI и конфигурации сходства"""

import json
from pathlib import Path

import pytest

from lab_analyzer.cli import cli_main
from lab_analyzer.config import load_similarity_config
from tests.cases import SIM_BASE, sim_raw


def test_cli_compare_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_path = tmp_path / "sim.json"
    cfg_path.write_text(
        json.dumps(
            {
                "config_version": "1",
                "n": 3,
                "exclude_template": True,
                "review_threshold": 0.3,
                "evidence_limit": 3,
                "templates": [
                    {
                        "assignment_id": "assignment-01",
                        "version": "1",
                        "text": "from typing import Iterable\n",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = load_similarity_config(cfg_path)
    assert loaded.review_threshold == pytest.approx(0.3)

    rows = [
        sim_raw("c-1", SIM_BASE, "st-1", assignment_id="assignment-01"),
        sim_raw("c-2", SIM_BASE, "st-2", assignment_id="assignment-01"),
        sim_raw("c-3", SIM_BASE, "st-3", assignment_id="assignment-02"),
    ]
    corpus_file = tmp_path / "corpus.jsonl"
    corpus_file.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )

    code = cli_main(
        [
            "compare",
            str(corpus_file),
            "c-1",
            "--top-k",
            "5",
            "--similarity-config",
            str(cfg_path),
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads(captured.out)
    hits_ids = [h["right_id"] for h in payload["top_k"]["hits"]]
    assert hits_ids == ["c-2"]
    assert "c-3" not in hits_ids


def test_cli_compare_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    corpus_file = tmp_path / "one.jsonl"
    corpus_file.write_text(
        json.dumps(sim_raw("only-1", SIM_BASE, "st-1")) + "\n",
        encoding="utf-8",
    )
    assert cli_main(["compare", str(corpus_file), "missing-id"]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "compare_failed"

    assert cli_main(["compare", str(tmp_path / "absent.jsonl"), "only-1"]) == 2
    assert json.loads(capsys.readouterr().err)["code"] == "source_unavailable"