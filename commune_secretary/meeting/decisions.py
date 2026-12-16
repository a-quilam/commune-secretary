"""Извлечение записанных решений (ТЗ §19).

ГорСек не принимает решения и не интерпретирует их: он воспроизводит только
явно записанное содержание. Дословный текст сохраняется; датированные записи
сопоставляются с исследуемым собранием; исторические решения не становятся
текущими. Недатированное описание новой карточки — кандидат, не доказанное
решение (ТЗ §19.5).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

from .models import Decision, DecisionKind, Evidence

# ==== Структурные правила датирования (ТЗ §19.3) ====
# Поддерживаемые форматы: ДД.ММ, ДД.ММ:, ДД.ММ.ГГГГ, в том числе в начале
# строки/элемента списка; жирное начертание **ДД.ММ**; дата как заголовок
# записи. Дата внутри содержательного предложения доказательством даты
# записи не считается.

DATE_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?(?:\*\*)?\s*:?\s+(.*)$",
    re.DOTALL,
)
YEAR_IN_TEXT_RE = re.compile(r"\b(\d{4})\s*г(?:ода|\.|)?\b")


@dataclass
class DecisionExtract:
    """Результат извлечения решений одной карточки."""

    decisions: list[Decision] = field(default_factory=list)
    kind: DecisionKind = DecisionKind.NOT_RECORDED
    diagnostics: list[str] = field(default_factory=list)


def _resolve_year(day: int, month: int, year: int | None, meeting_date: date) -> int | None:
    """Год для даты без года (ТЗ §19.4): контекст собрания, без автоподстановки.

    Запись относится к ближайшему году, когда эта дата могла быть: сравниваем
    с датой собрания; если месяц записи «впереди» месяца собрания более чем
    на полгода — вероятно, прошлогодняя запись (декабрь -> январь).
    Если однозначности нет — None (неопределённость сохраняется).
    """
    if year is not None:
        return year
    y = meeting_date.year
    candidate = date(y, month, day)
    delta = (meeting_date - candidate).days
    if delta < 0:
        # дата «в будущем» текущего года: либо прошлогодняя (декабрь/январь),
        # либо будущая запись. Не угадываем без перехода через Новый год.
        if meeting_date.month <= 3 and month >= 11:
            # собрание в январе-марте, запись в ноябре-декабре: прошлый год
            return y - 1
        return None
    if delta <= 365:
        return y
    return None


def extract_from_description(
    description: str | None,
    *,
    meeting_date: date,
    task_uuid: str | None,
    task_public_id: str | None,
    created_during_meeting: bool,
    historical_version_available: bool | None,
) -> DecisionExtract:
    """Извлечение решений из описания карточки (ТЗ §19.1, §19.3, §19.5).

    - записи вида «24.11 Леша спросит...» — датированные записи;
    - совпадение даты с датой собрания -> текущее решение;
    - другая дата -> историческое решение;
    - недатированное описание созданной во время собрания карточки —
      кандидат текущего решения (не подтверждено без истории версий).
    """
    out = DecisionExtract()
    if not description or not description.strip():
        out.diagnostics.append("DECISION_NOT_FOUND: no description")
        return out

    paragraphs = [p.strip() for p in description.split("\n") if p.strip()]
    found_dated = False
    undated_chunks: list[str] = []

    for para in paragraphs:
        m = DATE_LINE_RE.match(para)
        if m:
            day, month = int(m.group(1)), int(m.group(2))
            year_raw = int(m.group(3)) if m.group(3) else None
            body = (m.group(4) or "").strip()
            if not (1 <= day <= 31 and 1 <= month <= 12):
                undated_chunks.append(para)
                continue
            found_dated = True
            y = _resolve_year(day, month, year_raw, meeting_date)
            recorded = f"{day:02d}.{month:02d}" + (f".{year_raw}" if year_raw else "")
            belongs = "unknown"
            diag: list[str] = []
            if y is None:
                belongs = "unknown"
                diag.append("DECISION_DATE_AMBIGUOUS: year not determinable")
            else:
                d = date(y, month, day)
                belongs = "current" if d == meeting_date else "historical"
            out.decisions.append(
                Decision(
                    text=para if not body else para,  # исходная строка дословно
                    source_type="description",
                    task_uuid=task_uuid,
                    task_public_id=task_public_id,
                    recorded_date=recorded,
                    belongs_to=belongs,
                    evidence=Evidence(
                        kind="description_text",
                        reference=f"{task_public_id or task_uuid}: {para[:80]}",
                        detail=f"resolved year {y}" if y else "year unresolved",
                    ),
                    historical_version_available=historical_version_available,
                )
            )
            out.diagnostics.extend(diag)
        else:
            undated_chunks.append(para)

    # недатированное содержимое
    if undated_chunks:
        undated_text = "\n".join(undated_chunks).strip()
        if created_during_meeting:
            # ТЗ §19.5: кандидат текущего решения, не доказанное решение
            out.decisions.append(
                Decision(
                    text=undated_text,
                    source_type="description",
                    task_uuid=task_uuid,
                    task_public_id=task_public_id,
                    recorded_date=None,
                    belongs_to="unknown",
                    evidence=Evidence(
                        kind="description_text",
                        reference=f"{task_public_id or task_uuid}: undated description",
                        detail="candidate: card created during meeting; version history "
                        + ("available" if historical_version_available else "unavailable"),
                    ),
                    historical_version_available=historical_version_available,
                )
            )
            out.diagnostics.append(
                "DECISION_VERSION_UNKNOWN: undated text of card created during meeting is a candidate only"
                if not historical_version_available
                else "DECISION_VERSION_UNKNOWN: version history availability marked"
            )
        else:
            # постановка вопроса/контекст — не решение (ТЗ §19.1)
            out.diagnostics.append("DECISION_NOT_FOUND: undated description of pre-existing card is context, not decision")

    # итоговый тип (ТЗ §19.2)
    if not out.decisions:
        out.kind = DecisionKind.NOT_RECORDED
    else:
        currents = [d for d in out.decisions if d.belongs_to == "current"]
        historicals = [d for d in out.decisions if d.belongs_to == "historical"]
        unknowns = [d for d in out.decisions if d.belongs_to == "unknown"]
        if currents and not historicals and all(
            d.recorded_date for d in currents
        ):
            out.kind = DecisionKind.CONFIRMED_CURRENT
        elif currents and any(d.recorded_date is None for d in currents):
            out.kind = DecisionKind.CANDIDATE_CURRENT
        elif historicals and currents:
            out.kind = DecisionKind.CONFLICTING
            out.diagnostics.append("DECISION_CONFLICTING_EVIDENCE: dated entries of different meetings")
        elif historicals and not currents:
            out.kind = DecisionKind.HISTORICAL
        elif unknowns:
            out.kind = DecisionKind.DATE_UNKNOWN
    return out


def kind_label(kind: DecisionKind) -> str:
    """Честная формулировка состояния решения для протокола (ТЗ §19.7)."""
    return {
        DecisionKind.CONFIRMED_CURRENT: "Записанное решение",
        DecisionKind.CANDIDATE_CURRENT: "Кандидат записанного решения (дословно)",
        DecisionKind.HISTORICAL: "Записанное решение относится к предыдущему собранию",
        DecisionKind.DATE_UNKNOWN: "Датировка записанного решения не установлена",
        DecisionKind.NOT_RECORDED: "Новое решение не зафиксировано",
        DecisionKind.SOURCE_UNAVAILABLE: "Источник решений недоступен",
        DecisionKind.CONFLICTING: "Противоречивые свидетельства о решении",
    }[kind]


def movement_facts(timeline_summary: dict) -> list[str]:
    """Подтверждённые факты состояния (ТЗ §19.6) — без трактовки как решений.

    timeline_summary: {"moved_to_transfer": bool, "moved_to_done": bool,
    "completed": bool, "assignee_changed": bool}
    """
    facts: list[str] = []
    if timeline_summary.get("moved_to_transfer"):
        facts.append("Вопрос перенесён")
    if timeline_summary.get("moved_to_done"):
        facts.append("Карточка перемещена в «Готово»")
    if timeline_summary.get("completed"):
        facts.append("Карточка отмечена выполненной")
    if timeline_summary.get("assignee_changed"):
        facts.append("Назначение изменилось")
    return facts
