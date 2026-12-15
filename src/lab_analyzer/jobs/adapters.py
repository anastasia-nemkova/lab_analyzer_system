"""
Адаптеры анализаторов для тестов и измерений.

ControlledAnalyzer управляется событиями/барьерами из тестов (задержка, ошибка, зависание).
Остальные адаптеры пригодны как для потоков, так и для отдельных процессов.
"""

import threading
import time
from typing import Literal

from lab_analyzer.errors import AnalysisFailure
from lab_analyzer.models import AnalysisContext, AnalysisReport, Finding, Submission
from lab_analyzer.reporting import make_report

ControlledMode = Literal["ok", "delay", "error", "hang"]

def _build_report(
    analyzer_id: str,
    version: str,
    submission: Submission,
    context: AnalysisContext,
    summary: str,
) -> AnalysisReport:
    finding = Finding(
        kind="rubric_feedback",
        score=None,
        evidence=(),
        explanation=summary,
    )
    return make_report(submission, context, analyzer_id, version, (finding,))

class ControlledAnalyzer:
    """
    Управляемый адаптер для детерминированных тестов:
      - ok: завершается сразу;
      - delay: ждёт открытия gate;
      - error: выбрасывает AnalysisFailure;
      - hang: блокируется до release_hung() или истечения hang_cap.
    """

    analyzer_version = "1.0"

    def __init__(
        self,
        analyzer_id: str = "controlled",
        mode: ControlledMode = "ok",
        *,
        hang_cap: float = 10.0,
    ) -> None:
        self.analyzer_id = analyzer_id
        self.mode: ControlledMode = mode
        self.gate = threading.Event()
        self._hang_release = threading.Event()
        self._hang_cap = hang_cap
        self._lock = threading.Lock()
        self._current = 0
        self.peak_concurrency = 0
        self.started_count = 0
        self.completed_count = 0
        self.entered = threading.Semaphore(0)
        self.started_submission_ids: list[str] = []

    def open_gate(self) -> None:
        self.gate.set()

    def release_hung(self) -> None:
        self._hang_release.set()

    @property
    def current_concurrency(self) -> int:
        with self._lock:
            return self._current

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        with self._lock:
            self._current += 1
            self.started_count += 1
            if self._current > self.peak_concurrency:
                self.peak_concurrency = self._current
            self.started_submission_ids.append(submission.submission_id)
        self.entered.release()
        try:
            if self.mode == "error":
                raise AnalysisFailure("Управляемая ошибка тестового адаптера")
            if self.mode == "delay":
                self.gate.wait(timeout=self._hang_cap)
            elif self.mode == "hang":
                self._hang_release.wait(timeout=self._hang_cap)
            return _build_report(
                self.analyzer_id,
                self.analyzer_version,
                submission,
                context,
                "анализ выполнен",
            )
        finally:
            with self._lock:
                self._current -= 1
                self.completed_count += 1

class SleepAnalyzer:
    """Блокирующая пауза text секунд — модель ожидания внешнего сервиса"""

    analyzer_id = "sleep"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        seconds = float(submission.text.strip() or "0")
        if seconds > 0:
            time.sleep(seconds)
        return _build_report(
            self.analyzer_id,
            self.analyzer_version,
            submission,
            context,
            f"пауза {seconds} с",
        )

class BusyAnalyzer:
    """CPU-нагрузка на чистом Python: число итераций берётся из submission.text"""

    analyzer_id = "busy"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        iterations = int(submission.text.strip() or "0")
        acc = 0
        for i in range(iterations):
            acc += (i * i) % 97
        return _build_report(
            self.analyzer_id,
            self.analyzer_version,
            submission,
            context,
            f"итераций={iterations}, acc={acc}",
        )

class HangAnalyzer:
    """Долгое зависание для проверки тайм-аута и принудительной остановки."""

    analyzer_id = "hang"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        time.sleep(86_400)
        raise AssertionError("Недостижимая точка после зависания")

class BoomAnalyzer:
    """Адаптер, гарантированно завершающийся ошибкой анализа."""

    analyzer_id = "boom"
    analyzer_version = "1.0"

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        raise AnalysisFailure("Ошибка адаптера boom")