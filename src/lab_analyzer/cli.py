"""
Командный интерфейс для импорта и анализа сдач из JSONL файлов
"""

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

from lab_analyzer import __version__
from lab_analyzer.app import build_application
from lab_analyzer.config import (
    DEFAULT_CONFIG,
    AppConfig,
    SimilarityConfig,
    load_config,
    load_similarity_config,
)
from lab_analyzer.corpus_loader import stream_load_submissions
from lab_analyzer.errors import AnalysisFailure, ConfigError
from lab_analyzer.importer import import_source
from lab_analyzer.reporting import report_to_dict
from lab_analyzer.sources import JSONLSource

EXIT_OK = 0  # полностью успешно
EXIT_ROW_ERRORS = 1  # ошибки отдельных строк либо анализа
EXIT_UNAVAILABLE = 2  # источник или конфигурация недоступны/некорректны

_LOGGER_NAME = "lab_analyzer"
_HANDLER_MARK = "_lab_analyzer_cli"


def _configure_logging(verbose: bool) -> None:
    """
    Настраивает логгер пакета в точке запуска
    """
    logger = logging.getLogger(_LOGGER_NAME)
    for old in logger.handlers[:]:
        if getattr(old, _HANDLER_MARK, False):
            logger.removeHandler(old)

    handler = logging.StreamHandler(sys.stderr)
    setattr(handler, _HANDLER_MARK, True)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))

    logger.addHandler(handler)
    logger.setLevel(logging.INFO if verbose else logging.WARNING)
    logger.propagate = False


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lab-analyzer",
        description="Приём и анализ лабораторных работ из JSONL",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, help="Доступные команды")

    imp = sub.add_parser("import", help="Импортировать файл сдач из JSONL")
    imp.add_argument("path", type=Path, help="Путь к JSONL-файлу")
    imp.add_argument("--config", type=Path, default=None, help="Путь к JSON-файлу конфигурации")
    imp.add_argument("-v", "--verbose", action="store_true", help="Журнал в stderr")
    imp.add_argument("--analyze", action="store_true", help="Запустить анализаторы из конфигурации")

    ana = sub.add_parser("analyze", help="Запустить анализатор для уже принятой сдачи")
    ana.add_argument("--config", type=Path, default=None, help="Путь к JSON-файлу конфигурации")
    ana.add_argument("-v", "--verbose", action="store_true", help="Журнал в stderr")
    ana.add_argument("submission_id", help="ID принятой сдачи")
    ana.add_argument("analyzer_name", help="Имя анализатора (например, length, template)")

    cmp = sub.add_parser("compare", help="Потоково загрузить корпус и найти top-k кандидатов")
    cmp.add_argument("path", type=Path, help="Путь к JSONL-файлу сдач")
    cmp.add_argument("submission_id", help="Идентификатор целевой сдачи")
    cmp.add_argument("--top-k", type=int, default=None, dest="top_k", help="Число кандидатов k")
    cmp.add_argument(
        "--assignment-id",
        type=str,
        default=None,
        dest="assignment_id",
        help="Фильтр по assignment_id",
    )
    cmp.add_argument(
        "--similarity-config",
        type=Path,
        default=None,
        dest="similarity_config",
        help="Путь к JSON-файлу конфигурации сходства",
    )
    cmp.add_argument(
        "--config", type=Path, default=None, help="Путь к JSON-файлу конфигурации приложения"
    )
    cmp.add_argument("-v", "--verbose", action="store_true", help="Журнал в stderr")

    return parser


def _error(code: str, message: str) -> None:
    print(json.dumps({"code": code, "message": message}, ensure_ascii=False), file=sys.stderr)


def _handle_import(args: argparse.Namespace, app: Any, config: AppConfig) -> int:
    """Обработка команды import"""
    try:
        summary = import_source(JSONLSource(args.path), app.submission_service)
    except (OSError, UnicodeError) as exc:
        _error("source_unavailable", str(exc))
        return EXIT_UNAVAILABLE

    output: dict[str, Any] = summary.to_dict()
    has_errors = bool(summary.errors)

    if args.analyze:
        reports: list[dict[str, Any]] = []
        analysis_errors: list[dict[str, str]] = []

        for submission_id in summary.accepted:
            for name in config.analyzers:
                try:
                    report = app.analysis_service.run(submission_id, name, app.context)
                except AnalysisFailure as exc:
                    analysis_errors.append(
                        {
                            "submission_id": submission_id,
                            "analyzer": name,
                            "message": exc.message,
                        }
                    )
                else:
                    reports.append(report_to_dict(report))

        output["reports"] = reports
        output["analysis_errors"] = analysis_errors
        has_errors = has_errors or bool(analysis_errors)

    print(json.dumps(output, ensure_ascii=False))
    return EXIT_ROW_ERRORS if has_errors else EXIT_OK


def _handle_analyze(args: argparse.Namespace, app: Any) -> int:
    """Обработка команды analyze"""
    try:
        report = app.analysis_service.run(args.submission_id, args.analyzer_name, app.context)
    except AnalysisFailure as exc:
        _error("analysis_failed", exc.message)
        return EXIT_ROW_ERRORS

    print(json.dumps(report_to_dict(report), ensure_ascii=False, indent=2))
    return EXIT_OK


def _handle_compare(args: argparse.Namespace, app: Any) -> int:
    """Обработка команды compare"""
    try:
        load_summary = stream_load_submissions(
            JSONLSource(args.path),
            app.submission_service,
            app.similarity_service,
        )
    except (OSError, UnicodeError) as exc:
        _error("source_unavailable", str(exc))
        return EXIT_UNAVAILABLE

    try:
        top_res = app.similarity_service.top_k(
            args.submission_id,
            args.top_k,
            assignment_id=args.assignment_id,
        )
    except (KeyError, ValueError, AnalysisFailure) as exc:
        _error("compare_failed", str(exc))
        return EXIT_ROW_ERRORS

    payload: dict[str, Any] = {
        "load_summary": {
            "loaded": load_summary.loaded,
            "duplicate": load_summary.duplicate,
            "errors": load_summary.errors,
        },
        "top_k": top_res.to_dict(),
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return EXIT_ROW_ERRORS if load_summary.errors else EXIT_OK


def cli_main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    _configure_logging(args.verbose)

    try:
        config: AppConfig = DEFAULT_CONFIG if args.config is None else load_config(args.config)
        sim_config: SimilarityConfig | None = (
            None
            if getattr(args, "similarity_config", None) is None
            else load_similarity_config(args.similarity_config)
        )
        app = build_application(config, similarity_config=sim_config)
    except ConfigError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False), file=sys.stderr)
        return EXIT_UNAVAILABLE
    except (OSError, UnicodeError) as exc:
        _error("config_unavailable", f"Конфигурация недоступна: {exc}")
        return EXIT_UNAVAILABLE

    if args.command == "import":
        return _handle_import(args, app, config)
    if args.command == "analyze":
        return _handle_analyze(args, app)
    if args.command == "compare":
        return _handle_compare(args, app)

    return EXIT_UNAVAILABLE


def main() -> None:
    sys.exit(cli_main())


if __name__ == "__main__":
    main()