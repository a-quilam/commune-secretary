"""Пакет surveys: контур опросов исполнителей (ТЗ §25–28).

Отбор задач -> определение ответственных (стикер «Ответственный» — основной
источник) -> сопоставление с реестром участников -> план персональных опросов
-> модель ответов -> сводка. Детерминированно, без сети и LLM.
"""

from commune_secretary.surveys.identity import AssigneeSource, PersonRef
from commune_secretary.surveys.models import (
    AnswerState,
    DeliveryState,
    Response,
    SurveyPlan,
    SurveyPlanItem,
    SurveySummary,
)
from commune_secretary.surveys.planning import SurveyPlanner
from commune_secretary.surveys.models import RecipientStatus
from commune_secretary.surveys.summary import SummaryBuilder
from commune_secretary.surveys.task_selection import TaskSelector

__all__ = [
    "AnswerState",
    "AssigneeSource",
    "DeliveryState",
    "PersonRef",
    "PlanItem",
    "RecipientStatus",
    "Response",
    "SummaryBuilder",
    "SurveyPlan",
    "SurveyPlanItem",
    "SurveyPlanner",
    "SurveySummary",
    "TaskSelector",
]
