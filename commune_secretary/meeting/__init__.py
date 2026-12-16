"""Пакет meeting: контур формирования протокола собрания (ТЗ §7).

Детерминированный конвейер без сети и LLM:
разбор шапки -> временные границы -> реконструкция -> классификация ->
извлечение решений -> каноническая модель -> рендереры.
"""

from commune_secretary.meeting.diagnostics import build_diagnostics_json, build_diagnostics_markdown
from commune_secretary.meeting.models import (
    Completeness,
    Decision,
    DecisionKind,
    Evidence,
    MeetingHeader,
    MeetingModel,
    Membership,
    ProtocolDoc,
    Question,
    QuestionOrigin,
    Section,
    TaskCard,
    TimeBoundaries,
    Timeline,
)
from commune_secretary.meeting.protocol import (
    CORE_ALGORITHM_VERSION,
    BuildInput,
    BuildOutput,
    MeetingBuilder,
)

__all__ = [
    "CORE_ALGORITHM_VERSION",
    "BuildInput",
    "BuildOutput",
    "Completeness",
    "Decision",
    "DecisionKind",
    "Evidence",
    "MeetingBuilder",
    "MeetingHeader",
    "MeetingModel",
    "Membership",
    "ProtocolDoc",
    "Question",
    "QuestionOrigin",
    "Section",
    "TaskCard",
    "TimeBoundaries",
    "Timeline",
    "build_diagnostics_json",
    "build_diagnostics_markdown",
]
