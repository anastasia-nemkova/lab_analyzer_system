"""Реестр анализаторов для заданий: встроенные и тестовые адаптеры"""

from lab_analyzer.app import default_registry
from lab_analyzer.jobs.adapters import (
    BoomAnalyzer,
    BusyAnalyzer,
    HangAnalyzer,
    SleepAnalyzer,
)
from lab_analyzer.registry import AnalyzerRegistry


def builtin_registry() -> AnalyzerRegistry:
    return default_registry()

def extended_registry() -> AnalyzerRegistry:
    registry = default_registry()
    registry.register("sleep", SleepAnalyzer)
    registry.register("busy", BusyAnalyzer)
    registry.register("hang", HangAnalyzer)
    registry.register("boom", BoomAnalyzer)
    return registry