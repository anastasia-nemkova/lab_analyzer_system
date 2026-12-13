"""
Токеновый baseline: ast.parse + tokenize -> n-граммы -> исключение шаблона
"""

import ast
import builtins
import io
import keyword
import sys
import tokenize
import warnings
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from lab_analyzer.config import SimilarityConfig, SimilarityMethod
from lab_analyzer.hashing import submission_hash
from lab_analyzer.models import FeatureDocument, FeatureStatus, Span, Submission

_SKIP_TOKENS = frozenset(
    {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENDMARKER,
        tokenize.ENCODING,
    }
)
_KEPT_NAMES = frozenset(keyword.kwlist) | frozenset(keyword.softkwlist) | frozenset(dir(builtins))


class InvalidSource(ValueError):
    """Исходный код не проходит синтаксический/лексический разбор"""


@dataclass(frozen=True, slots=True)
class Token:
    value: str
    start_line: int
    end_line: int


def source_tokens(source: str, method: SimilarityMethod = "token") -> list[Token]:
    """
    Возвращает значимые токены с координатами (без комментариев и служебных токенов)
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            ast.parse(source)
        result: list[Token] = []
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type in _SKIP_TOKENS:
                continue
            if token.type == tokenize.ERRORTOKEN:
                raise InvalidSource("Недопустимый токен")
            text = token.string
            if method == "normalized" and token.type == tokenize.NAME and text not in _KEPT_NAMES:
                text = "ID"
            value = f"{token.type}\x1f{text}"
            result.append(Token(value, token.start[0], token.end[0]))
        return result
    except (SyntaxError, ValueError, tokenize.TokenError, RecursionError, MemoryError) as exc:
        raise InvalidSource(f"Некорректный Python: {type(exc).__name__}") from exc


def ngrams(tokens: list[Token], n: int) -> Iterator[tuple[str, Span]]:
    """Строит непрерывные токеновые n-граммы по исходной последовательности токенов"""
    if isinstance(n, bool) or n < 1:
        raise ValueError("n должен быть положительным целым числом")
    for i in range(len(tokens) - n + 1):
        window = tokens[i : i + n]
        feature = "\x1e".join(token.value for token in window)
        yield feature, Span(window[0].start_line, window[-1].end_line)


def find_template_spans(code: str, templates: Iterable[str]) -> tuple[Span, ...]:
    """
    Находит точные совпадения строк шаблона в исходном коде без сдвига нумерации строк
    """
    source_lines = code.splitlines()
    if not source_lines:
        return ()
    found: set[Span] = set()
    for template in templates:
        tpl_lines = template.splitlines()
        width = len(tpl_lines)
        if width == 0 or width > len(source_lines):
            continue
        idx = 0
        while idx + width <= len(source_lines):
            if source_lines[idx : idx + width] == tpl_lines:
                found.add(Span(idx + 1, idx + width))
                idx += width
            else:
                idx += 1
    return tuple(sorted(found, key=lambda s: (s.start_line, s.end_line)))


def extract_features(submission: Submission, config: SimilarityConfig) -> FeatureDocument:
    """
    Извлекает множество n-грамм для сдачи
    """
    status: FeatureStatus = "ok"
    features: dict[str, Span] = {}
    spans: tuple[Span, ...] = ()

    if len(submission.code) > config.max_source_chars:
        status = "too_large"
    else:
        try:
            tokens = source_tokens(submission.code, config.method)
        except InvalidSource:
            status = "syntax_error"
        else:
            if config.exclude_template:
                spans = find_template_spans(
                    submission.code, config.templates_for(submission.assignment_id)
                )
            excluded = {
                line for span in spans for line in range(span.start_line, span.end_line + 1)
            }
            for feature, span in ngrams(tokens, config.n):
                if excluded and any(
                    line in excluded for line in range(span.start_line, span.end_line + 1)
                ):
                    continue
                features.setdefault(sys.intern(feature), span)

    return FeatureDocument(
        submission_id=submission.submission_id,
        student_id=submission.student_id,
        assignment_id=submission.assignment_id,
        content_hash=submission_hash(submission),
        status=status,
        features=features,
        template_spans=spans,
    )