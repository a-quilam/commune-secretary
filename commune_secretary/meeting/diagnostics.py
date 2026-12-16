"""Диагностический отчёт по карточкам (ТЗ §20).

Машинный JSON и читаемый Markdown. В отчёте присутствуют и включённые, и
исключённые карточки; владелец может понять, почему вопрос отсутствует в
протоколе.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .models import MeetingModel, TaskCard, Timeline
from .protocol import BuildOutput


def build_diagnostics_json(out: BuildOutput) -> dict:
    """Машинное JSON-представление отчёта отбора (ТЗ §20)."""
    m = out.model
    included = []
    for q in (m.questions if m else []):
        included.append(
            {
                "task_uuid": q.card.task_uuid,
                "public_id": q.card.public_id,
                "title": q.card.title,
                "section": q.section.value if q.section else None,
                "origin": q.origin.value,
                "membership": q.membership.value,
                "membership_reasons": q.membership_reasons,
                "classification_reasons": q.classification_reasons,
                "carried_note": q.carried_note,
                "decision_kind": q.decision_kind.value,
                "decisions": [
                    {
                        "text": d.text,
                        "recorded_date": d.recorded_date,
                        "belongs_to": d.belongs_to,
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
    for q in (m.questions if m else []):
        lines.append("")
        lines.append(f"### {q.card.public_id or q.card.task_uuid} — {q.card.title or '?'}")
        section_title = {
            "old_questions": "Старые вопросы",
            "carried_questions": "Перенесённые вопросы",
            "new_questions": "Новые вопросы",
        }.get(q.section.value if q.section else "", "?")
        lines.append(f"- Раздел: {section_title}")
        lines.append(f"- Происхождение: {q.origin.value}; принадлежность: {q.membership.value}")
        lines.append("- Основания классификации:")
        for r in q.classification_reasons + q.membership_reasons:
            lines.append(f"  - {r}")
        if q.decisions:
            for d in q.decisions:
                mark = {"current": "Новое решение", "historical": "Предыдущее решение", "unknown": "Текст без даты"}[
                    d.belongs_to
                ]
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
