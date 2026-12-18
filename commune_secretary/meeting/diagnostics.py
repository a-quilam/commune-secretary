"""Диагностический отчёт по карточкам (ТЗ §20, Q2 §4.7).

Машинный JSON и читаемый Markdown. В отчёте присутствуют и включённые, и
исключённые карточки; владелец может понять, почему вопрос отсутствует в
протоколе.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from .models import Completeness

if TYPE_CHECKING:  # только типизация: protocol импортирует diagnostics
    from .protocol import BuildOutput


@dataclass
class AcceptanceFacts:
    """Факты приёмки реконструкции (ТЗ Q2 §4.7, нормативный код)."""

    valid_snapshot: bool = False  # снимок прошёл проверку целостности
    unique_page: bool = False  # страница собрания найдена однозначно
    has_meaningful_draft: bool = False  # черновик построен из полученных данных
    required_coverage_complete: bool = False  # страницы/истории/метаданные получены
    historical_header_verified: bool = False  # шапка не менялась после cutoff
    boundaries_verified: bool = False  # начало и конец установлены без конфликта
    significant_unknowns: bool = False  # есть значимые неопределённости


def reconstruction_completeness(f: AcceptanceFacts) -> Completeness:
    """Нормативный код полноты реконструкции (ТЗ Q2 §4.7).

    not (valid_snapshot and unique_page and has_meaningful_draft) -> failed;
    not required_coverage_complete or not historical_header_verified
    or not boundaries_verified or significant_unknowns -> partial; иначе complete.
    """
    if not (f.valid_snapshot and f.unique_page and f.has_meaningful_draft):
        return Completeness.FAILED
    if (
        not f.required_coverage_complete
        or not f.historical_header_verified
        or not f.boundaries_verified
        or f.significant_unknowns
    ):
        return Completeness.PARTIAL
    return Completeness.COMPLETE


def historical_version_of(page_updated_at: datetime | None, cutoff: datetime | None) -> str:
    """Версия шапки/карточек для исторического среза (ТЗ Q2 §4.7).

    as_of_verified — объект не менялся после технической границы;
    current_version — правка после cutoff (историческая версия недоказуема);
    unknown — штампы отсутствуют/несравнимы.
    """
    if page_updated_at is None or cutoff is None:
        return "unknown"
    if page_updated_at <= cutoff:
        return "as_of_verified"
    return "current_version"


def build_diagnostics_json(out: BuildOutput) -> dict:
    """Машинное JSON-представление отчёта отбора (ТЗ §20)."""
    m = out.model
    included = []
    for q in m.questions if m else []:
        included.append(
            {
                "task_uuid": q.card.task_uuid,
                "public_id": q.card.public_id,
                "title": q.card.title,
                "section": q.section.value if q.section else None,
                "origin": q.origin.value,
                "origin_reason": q.reason_code,
                "membership": q.membership.value,
                "disposition": q.disposition.value,
                "evidence_refs": q.evidence_refs,
                "membership_reasons": q.membership_reasons,
                "classification_reasons": q.classification_reasons,
                "carried_note": q.carried_note,
                "decision_kind": q.decision_kind.value,
                "decisions": [
                    {
                        "text": d.text,
                        "recorded_date": d.recorded_date,
                        "belongs_to": d.belongs_to,
                        "kind": d.kind.value if d.kind else None,
                        "provenance_key": d.provenance_key,
                        "source_type": d.source_type,
                        "evidence": d.evidence.reference if d.evidence else None,
                        "historical_version_available": d.historical_version_available,
                    }
                    for d in q.decisions
                ],
                "diagnostics": q.diagnostics,
            }
        )
    return {
        "meeting_date": m.meeting_date if m else None,
        "page_uuid": m.page_uuid if m else None,
        "completeness": m.completeness.value if m else "failed",
        "source_complete": m.source_complete if m else None,
        "historical_version": m.historical_version if m else "unknown",
        "diagnostic_codes": m.ambiguities if m else [],
        "reconstruction_limits": m.reconstruction_limits if m else [],
        "included": included,
        "excluded": out.excluded,
        "collector_diagnostics": out.diagnostics.entries,
    }


def build_diagnostics_markdown(out: BuildOutput) -> str:
    """Читаемое Markdown-представление отчёта (ТЗ §20, пример структуры)."""
    m = out.model
    lines: list[str] = []
    lines.append(f"# Диагностический отчёт: собрание {m.meeting_date if m else '?'}")
    if m:
        lines.append("")
        lines.append(f"Полнота: **{m.completeness.value}**")
        lines.append("")
        src = "полный" if m.source_complete else "неполный/неизвестно"
        lines.append(f"Получение источника: {src}; историческая версия: {m.historical_version}")
        if m.reconstruction_limits:
            lines.append("")
            lines.append("Ограничения реконструкции:")
            for lim in m.reconstruction_limits:
                lines.append(f"- {lim}")
        if m.ambiguities:
            lines.append("")
            lines.append(f"Диагностические коды: {', '.join(m.ambiguities)}")
    lines.append("")
    lines.append("## Включённые карточки")
    for q in m.questions if m else []:
        lines.append("")
        lines.append(f"### {q.card.public_id or q.card.task_uuid} — {q.card.title or '?'}")
        section_title = {
            "old_questions": "Старые вопросы",
            "carried_questions": "Перенесённые вопросы",
            "new_questions": "Новые вопросы",
        }.get(q.section.value if q.section else "", "?")
        lines.append(f"- Раздел: {section_title}")
        lines.append(f"- Происхождение: {q.origin.value} ({q.reason_code or '?'}); "
                     f"принадлежность: {q.membership.value}; состояние: {q.disposition.value}")
        lines.append("- Основания классификации:")
        for r in q.classification_reasons + q.membership_reasons:
            lines.append(f"  - {r}")
        if q.decisions:
            for d in q.decisions:
                mark = {
                    "current": "Новое решение",
                    "historical": "Предыдущее решение",
                    "unknown": "Текст без даты",
                }[d.belongs_to]
                lines.append(f"- {mark} ({d.recorded_date or 'дата неизвестна'}): {d.text}")
        else:
            lines.append("- Новое решение не зафиксировано")
        if q.diagnostics:
            lines.append(f"- Диагностика: {', '.join(q.diagnostics)}")

    lines.append("")
    lines.append("## Исключённые и неопределённые карточки")
    for ex in out.excluded:
        lines.append("")
        pid = ex.get("public_id") or ex.get("task_uuid", "?")
        title = ex.get("title") or "(без названия)"
        lines.append(f"### {pid} — {title}")
        lines.append(f"- Основание: {'; '.join(ex.get('reasons', [ex.get('reason', '?')]))}")
        if ex.get("diagnostics"):
            lines.append(f"- Диагностика: {', '.join(ex['diagnostics'])}")
        if ex.get("classification"):
            lines.append(f"- Классификация: {'; '.join(ex['classification'])}")
    lines.append("")
    return "\n".join(lines)
