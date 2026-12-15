"""Точка входа дочернего процесса для SubprocessBackend"""

import json
import sys

from lab_analyzer.errors import AnalysisFailure
from lab_analyzer.jobs.backends import analyze_sync, encode_answer, load_factory
from lab_analyzer.jobs.serialization import context_from_dict, submission_from_dict


def main() -> int:
    raw_input = sys.stdin.read()
    if not raw_input:
        payload = {"ok": False, "message": "Пустой запрос в дочерний процесс"}
        sys.stdout.write(json.dumps(payload, ensure_ascii=False))
        return 0

    request = json.loads(raw_input)
    try:
        registry = load_factory(request["registry"])()
        report = analyze_sync(
            registry,
            submission_from_dict(request["submission"]),
            request["analyzer_id"],
            context_from_dict(request["context"]),
        )
        answer = encode_answer(report)
    except AnalysisFailure as exc:
        answer = {"ok": False, "message": exc.message}
    except Exception as exc:
        answer = {"ok": False, "message": f"Внутренняя ошибка: {type(exc).__name__}"}

    sys.stdout.write(json.dumps(answer, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())