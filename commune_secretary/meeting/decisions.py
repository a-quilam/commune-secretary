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
from datetime import date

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

# Явная маркировка решения (ТЗ Q2 §5.2): «Решение:», «Решили:» в начале строки.
EXPLICIT_DECISION_RE = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:Решение|Решили)\s*:", re.IGNORECASE)

# Стикеры и служебные поля — не решения (ТЗ Q2 §5.2): события с field=sticker
# не являются изменением описания; стикеры «Статус»/«Ответственный»/
# «Кто поднял вопрос?» решением не считаются.
NON_DECISION_STICKER_TITLES = ("Статус", "Ответственный", "Кто поднял вопрос?")


@dataclass
class DecisionEvidence:
    """Выделенный кандидат записи решения (ТЗ Q2 §5.2).

    Функция classify_decision применяется к выделенному кандидату записи,
    не ко всему описанию.
    """

    text: str = ""
    explicit_decision: bool = False  # маркировка «Решение:»/«Решили:»/датированный блок
    belongs_to_current: bool = False
    belongs_to_other: bool = False
    provenance_conflict: bool = False
    existed_by_cutoff: bool | None = None  # None — неизвестно (история версий недоступна)
    is_sticker: bool = False  # событие field=sticker / стикер-статус
    sticker_title: str | None = None


def classify_decision(e: DecisionEvidence) -> tuple[DecisionKind, list[str]]:
    """Нормативный код записи решения (ТЗ Q2 §5.2).

    пусто → not_recorded; provenance_conflict → candidate;
    belongs_to_other and not belongs_to_current → historical;
    explicit_decision and belongs_to_current and existed_by_cutoff
    and not belongs_to_other → confirmed_current; иначе candidate.
    """
    reasons: list[str] = []
    if e.is_sticker:
        reasons.append("DECISION_STICKER_NOT_DECISION")
        if e.sticker_title in NON_DECISION_STICKER_TITLES:
            reasons.append(f"sticker {e.sticker_title!r} is status, not a decision")
        return DecisionKind.NOT_RECORDED, reasons
    if not (e.text or "").strip():
        reasons.append("DECISION_NOT_FOUND: empty record")
        return DecisionKind.NOT_RECORDED, reasons
    if e.provenance_conflict:
        reasons.append("DECISION_PROVENANCE_CONFLICT: record is a candidate, not confirmed")
        return DecisionKind.CANDIDATE_CURRENT, reasons
    if e.belongs_to_other and not e.belongs_to_current:
        reasons.append("DECISION_OTHER_MEETING: dated entry of another meeting")
        return DecisionKind.HISTORICAL, reasons
    if (
        e.explicit_decision
        and e.belongs_to_current
        and bool(e.existed_by_cutoff)
        and not e.belongs_to_other
    ):
        reasons.append("DECISION_CONFIRMED: explicit record with proven version")
        return DecisionKind.CONFIRMED_CURRENT, reasons
    reasons.append("DECISION_CANDIDATE: record not proven as confirmed current decision")
    return DecisionKind.CANDIDATE_CURRENT, reasons


@dataclass
class DecisionExtract:
    """Результат извлечения решений одной карточки."""

    decisions: list[Decision] = field(default_factory=list)
    kind: DecisionKind = DecisionKind.NOT_RECORDED
    diagnostics: list[str] = field(default_factory=list)


def _resolve_year(day: int, month: int, year: int | None, meeting_date: date) -> int | None:
    """Год для даты без года (ТЗ §19.4): контекст собрания, без автоподстановки.

    - год записан — берём его;
    - дата в пределах ~полугода до собрания — текущий год;
    - дата «в будущем» в окне перехода через Новый год (собрание в январе–
      марте, запись в ноябре–декабре) — прошлый год;
    - иначе год однозначно не устанавливается — None (неопределённость
      сохраняется, ТЗ §19.4).
    """
    if year is not None:
        return year
    y = meeting_date.year
    try:
        candidate = date(y, month, day)
    except ValueError:
        # невозможная календарная дата (31.02, 29.02 невисокосного): год не
        # устанавливается — не угадываем и не роняем сборку (ТЗ §19.4)
        return None
    delta = (meeting_date - candidate).days
    if delta < 0:
        # дата «в будущем» текущего года: прошлогодняя только в окне НГ
        if meeting_date.month <= 3 and month >= 11:
            return y - 1
        return None
    if delta <= 183:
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
    changed_in_window: bool = False,
) -> DecisionExtract:
    """Извлечение решений из описания карточки (ТЗ §19.1, §19.3, §19.5, Q2 §5.2).

    - записи вида «24.11 Леша спросит...» — датированные записи;
    - совпадение даты с датой собрания -> текущее решение;
    - другая дата -> историческое решение;
    - недатированное описание созданной во время собрания карточки —
      кандидат текущего решения (не подтверждено без истории версий);
    - явная маркировка «Решение:»/«Решили:» — кандидат (или подтверждённое
      текущее при доказанной версии в окне);
    - класс каждой записи определяет classify_decision (Q2 §5.2).
    """
    out = DecisionExtract()
    if not description or not description.strip():
        out.diagnostics.append("DECISION_NOT_FOUND: no description")
        return out

    paragraphs = [p.strip() for p in description.split("\n") if p.strip()]
    undated_chunks: list[str] = []
    seen_records: set[tuple] = set()

    for para_idx, para in enumerate(paragraphs):
        m = DATE_LINE_RE.match(para)
        if m:
            day, month = int(m.group(1)), int(m.group(2))
            year_raw = int(m.group(3)) if m.group(3) else None
            body = (m.group(4) or "").strip()
            if not (1 <= day <= 31 and 1 <= month <= 12):
                undated_chunks.append(para)
                continue
            y = _resolve_year(day, month, year_raw, meeting_date)
            recorded = f"{day:02d}.{month:02d}" + (f".{year_raw}" if year_raw else "")
            belongs = "unknown"
            diag: list[str] = []
            if y is None:
                belongs = "unknown"
                diag.append("DECISION_DATE_AMBIGUOUS: year not determinable")
            else:
                try:
                    d = date(y, month, day)
                except ValueError:
                    # невозможная календарная дата (31.02, 29.02 невисокосного):
                    # не угадываем и не роняем сборку — запись недоказуема
                    belongs = "unknown"
                    diag.append("DECISION_DATE_AMBIGUOUS: impossible calendar date")
                else:
                    belongs = "current" if d == meeting_date else "historical"
            # класс конкретной записи — по нормативному коду Q2 §5.2.
            # existed_by_cutoff — доказанная на границе сбора версия текста:
            # карточка создана в собрание ИЛИ текст менялся в окне и
            # историческая версия доступна. Запись даты сама по себе не
            # доказывает, что версия текста существовала на 06:00 (ТЗ L580).
            version_proven = bool(created_during_meeting) or bool(
                changed_in_window and historical_version_available
            )
            kind, reasons = classify_decision(
                DecisionEvidence(
                    text=para,
                    explicit_decision=True,  # датированный блок — явная запись
                    belongs_to_current=belongs == "current",
                    belongs_to_other=belongs == "historical",
                    existed_by_cutoff=version_proven,
                )
            )
            provenance = f"{task_public_id or task_uuid}#p{para_idx}: {para[:60]}"
            dedupe_key = (recorded, para, provenance)
            if dedupe_key in seen_records:
                out.diagnostics.append("DECISION_DUPLICATE_DROPPED: same record and provenance")
                continue
            seen_records.add(dedupe_key)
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
                        reference=provenance,
                        detail=f"resolved year {y}" if y else "year unresolved",
                    ),
                    historical_version_available=historical_version_available,
                    kind=kind,
                    provenance_key=provenance,
                    reason_codes=reasons,
                )
            )
            out.diagnostics.extend(diag)
        else:
            undated_chunks.append(para)

    # недатированное содержимое
    if undated_chunks:
        undated_text = "\n".join(undated_chunks).strip()
        marked = any(EXPLICIT_DECISION_RE.match(p) for p in undated_chunks)
        if created_during_meeting or marked:
            # ТЗ §19.5 / Q2 §5.2: кандидат текущего решения. Для карточки,
            # созданной в собрании, любой текст описания написан не раньше
            # собрания; для явной маркировки на старой карточке связь с
            # текущим собранием доказывается версией в окне.
            kind, reasons = classify_decision(
                DecisionEvidence(
                    text=undated_text,
                    explicit_decision=bool(created_during_meeting or marked),
                    belongs_to_current=bool(created_during_meeting or changed_in_window),
                    belongs_to_other=False,
                    existed_by_cutoff=(
                        historical_version_available
                        if (marked and changed_in_window) or created_during_meeting
                        else None
                    ),
                )
            )
            provenance = f"{task_public_id or task_uuid}: undated description"
            out.decisions.append(
                Decision(
                    text=undated_text,
                    source_type="description",
                    task_uuid=task_uuid,
                    task_public_id=task_public_id,
                    recorded_date=None,
                    belongs_to="current",
                    evidence=Evidence(
                        kind="description_text",
                        reference=provenance,
                        detail="candidate: card created during meeting; version history "
                        + ("available" if historical_version_available else "unavailable")
                        if created_during_meeting
                        else "explicit decision mark; provenance from window version",
                    ),
                    historical_version_available=historical_version_available,
                    kind=kind,
                    provenance_key=provenance,
                    reason_codes=reasons,
                )
            )
            if not historical_version_available:
                out.diagnostics.append(
                    "DECISION_VERSION_UNKNOWN: historical version of description unavailable; "
                    "text is a candidate, existence at collection time unproven"
                )
        else:
            # постановка вопроса/контекст — не решение (ТЗ §19.1)
            out.diagnostics.append(
                "DECISION_NOT_FOUND: undated description of pre-existing card is context, not decision"
            )

    # итоговый тип (ТЗ §19.2)
    if not out.decisions:
        out.kind = DecisionKind.NOT_RECORDED
    else:
        currents = [d for d in out.decisions if d.belongs_to == "current"]
        historicals = [d for d in out.decisions if d.belongs_to == "historical"]
        unknowns = [d for d in out.decisions if d.belongs_to == "unknown"]
        if historicals and (currents or unknowns):
            out.kind = DecisionKind.CONFLICTING
            out.diagnostics.append(
                "DECISION_CONFLICTING_EVIDENCE: dated entries of different meetings"
            )
        elif currents and any(d.kind is DecisionKind.CONFIRMED_CURRENT for d in currents):
            # итог подтверждён, только если подтверждена сама запись (доказанная
            # версия текста); дата в записи сама по себе не доказывает версию
            # на 06:00 (ТЗ L580)
            out.kind = DecisionKind.CONFIRMED_CURRENT
        elif currents and not unknowns:
            # недатированный кандидат текущего решения с доступной историей версий
            out.kind = DecisionKind.CANDIDATE_CURRENT
        elif unknowns:
            # неизвестно, существовал ли текст к моменту сбора (ТЗ §19.5):
            # датировка принадлежности не установлена
            out.kind = DecisionKind.DATE_UNKNOWN
        else:
            out.kind = DecisionKind.HISTORICAL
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
