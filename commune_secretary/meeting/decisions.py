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
from .readable import html_to_readable

# Блочная HTML-разметка: только для неё описание разбирается как блоки после
# html_to_readable; инлайновый HTML в обычной строке сохраняется дословно.
_HTML_BLOCK_RE = re.compile(
    r"</?(?:p|div|section|article|table|thead|tbody|tr|ul|ol|li|h[1-6]|blockquote|pre)\b[^<>]*>",
    re.IGNORECASE,
)
_TABLE_RE = re.compile(r"<table\b[^>]*>.*?</table\s*>", re.IGNORECASE | re.DOTALL)
_TABLE_PLACEHOLDER_RE = re.compile(r"^@@HORSEC_TABLE_(\d+)@@$")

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
EXPLICIT_DECISION_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:[#>\s]|[*_]{2})*"
    r"(?:(?:Решение(?:\s+собрания)?|Решили|Приняли|Согласованный\s+бюджет|Не\s+запостим)"
    r"\b\s*(?:[:\-—–]|\s|$)|Итог(?:\s+собрания)?\s*[:\-—–])",
    re.IGNORECASE,
)

# Маркер может стоять внутри абзаца (после жирного фрагмента или предложения),
# а не только в начале строки.
INLINE_DECISION_MARKER_RE = re.compile(
    r"(?:^|[\n\r.!?;]\s+|\s)(?:"
    r"Решение(?:\s+собрания)?\s*[:\-—–]"
    r"|Решили\s*[:\-—–]"
    r"|Итог\s*[:\-—–]"
    r"|Приняли\b"
    r"|Согласованный\s+бюджет\b"
    r"|Не\s+запостим\b"
    r")",
    re.IGNORECASE,
)

# Условность/отрицание: запись не утверждается как принятое решение.
TENTATIVE_RE = re.compile(
    r"\b(?:предлагается|предлагаю|предложено|вроде\s+бы|возможно|вероятно|"
    r"наверное|кажется|якобы|по-видимому|не\s+исключено|стоит\s+рассмотреть|"
    r"может\s+быть)\b",
    re.IGNORECASE,
)

_QUESTION_START_RE = re.compile(
    r"^\s*(?:вопрос|обсуждение|постановка(?:\s+вопроса)?|тема|повестка)\b\s*(?:[:\-—–]|$)",
    re.IGNORECASE,
)


# Повествовательные/служебные датированные заметки — не запись решения.
_CONTEXT_NOTE_RE = re.compile(
    r"\b(?:обсуд\w*|рассмотрел\w*|заслушал\w*|сообщил\w*|уточнил\w*|"
    r"напомнил\w*|спросил\w*|поинтересовал\w*|ознакомил\w*|доложил\w*|"
    r"выступил\w*|провели\s+обсуждение|поступил\s+вопрос|"
    r"поднят\s+вопрос)\b",
    re.IGNORECASE,
)


def _has_decision_marker(text: str) -> bool:
    # Снимаем markdown-жирный, чтобы ловить «**Решение:**» и жирный внутри абзаца.
    normalized = re.sub(r"[*_]{2}", "", text or "")
    return bool(
        EXPLICIT_DECISION_RE.search(normalized)
        or INLINE_DECISION_MARKER_RE.search(normalized)
    )


def _looks_like_question(text: str) -> bool:
    """Датированная постановка вопроса / контекст — не запись решения."""
    s = (text or "").strip()
    if not s:
        return False
    if s.endswith("?"):
        return True
    if _QUESTION_START_RE.search(s):
        return True
    return bool(re.search(r"\b(?:постановка\s+вопроса|вопрос\s+на\s+рассмотрении)\b", s, re.I))


def _description_blocks(description: str) -> list[tuple[str, str, bool]]:
    """(исходный_фрагмент, читаемый_текст, is_html_block).

    Таблица не разрезается по строкам: она остаётся одним блоком целиком.
    """
    if not _HTML_BLOCK_RE.search(description):
        return [
            (p.strip(), p.strip(), False)
            for p in description.split("\n")
            if p.strip()
        ]
    tables: list[str] = []

    def _stash_table(m: re.Match) -> str:
        tables.append(m.group(0))
        return f"\n@@HORSEC_TABLE_{len(tables) - 1}@@\n"

    protected = _TABLE_RE.sub(_stash_table, description)
    readable = html_to_readable(protected)
    blocks: list[tuple[str, str, bool]] = []
    for raw_line in readable.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        pm = _TABLE_PLACEHOLDER_RE.match(line)
        if pm:
            raw_table = tables[int(pm.group(1))]
            table_text = html_to_readable(raw_table).strip()
            if table_text:
                blocks.append((raw_table, table_text, True))
        else:
            blocks.append((line, line, True))
    return blocks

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
        if TENTATIVE_RE.search(e.text or ""):
            reasons.append(
                "DECISION_TENTATIVE: предложение/условная формулировка не утверждается"
            )
            return DecisionKind.CANDIDATE_CURRENT, reasons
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
    meeting_end_date: date | None = None,
    related_to_meeting: bool = False,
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

    paragraphs = _description_blocks(description)
    undated_chunks: list[str] = []
    undated_marked = False
    seen_records: set[tuple] = set()

    for para_idx, (raw_para, para, is_html_block) in enumerate(paragraphs):
        m = DATE_LINE_RE.match(para)
        if m:
            day, month = int(m.group(1)), int(m.group(2))
            year_raw = int(m.group(3)) if m.group(3) else None
            body = (m.group(4) or "").strip()
            if not (1 <= day <= 31 and 1 <= month <= 12):
                undated_chunks.append(para)
                undated_marked = undated_marked or _has_decision_marker(para)
                continue
            body_question = _looks_like_question(body)
            # Вопрос-параграф — не запись решения, даже если в нём встречается
            # слово-маркер («Когда приняли бюджет?»): маркер без пунктуации
            # не делает вопрос подтверждённым решением.
            if body_question or _looks_like_question(para):
                out.diagnostics.append(
                    "DECISION_NOT_FOUND: dated question statement is not a decision"
                )
                continue
            if _CONTEXT_NOTE_RE.search(body) and not _has_decision_marker(para):
                out.diagnostics.append(
                    "DECISION_NOT_FOUND: dated narrative/context is not a decision"
                )
                continue
            if (
                year_raw is None
                and meeting_end_date is not None
                and meeting_end_date > meeting_date
                and (month, day) == (meeting_end_date.month, meeting_end_date.day)
            ):
                # датированный блок после полуночи принадлежит собранию
                # предыдущего дня (год — год окончания собрания)
                y = meeting_end_date.year
            else:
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
                    # запись после полуночи до окончания собрания может
                    # относиться к собранию предыдущего дня
                    is_overnight_tail = (
                        meeting_end_date is not None
                        and meeting_end_date > meeting_date
                        and d == meeting_end_date
                    )
                    belongs = (
                        "current" if d == meeting_date or is_overnight_tail else "historical"
                    )
            # класс конкретной записи — по нормативному коду Q2 §5.2.
            # existed_by_cutoff — доказанная на границе сбора версия текста:
            # карточка создана в собрание ИЛИ текст менялся в окне и
            # историческая версия доступна. Запись даты сама по себе не
            # доказывает, что версия текста существовала на 06:00 (ТЗ L580).
            version_proven = bool(created_during_meeting) or bool(
                changed_in_window and historical_version_available
            )
            decision_text = para if is_html_block else raw_para
            kind, reasons = classify_decision(
                DecisionEvidence(
                    text=decision_text,
                    explicit_decision=True,  # датированный блок — явная запись
                    belongs_to_current=belongs == "current",
                    belongs_to_other=belongs == "historical",
                    existed_by_cutoff=version_proven,
                )
            )
            provenance = f"{task_public_id or task_uuid}#p{para_idx}: {para[:60]}"
            dedupe_key = (recorded, decision_text, provenance)
            if dedupe_key in seen_records:
                out.diagnostics.append("DECISION_DUPLICATE_DROPPED: same record and provenance")
                continue
            seen_records.add(dedupe_key)
            out.decisions.append(
                Decision(
                    text=decision_text,  # исходная строка дословно (HTML — читаемый блок)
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
            if _looks_like_question(para):
                out.diagnostics.append(
                    "DECISION_NOT_FOUND: question/context statement is not a decision"
                )
                continue
            undated_chunks.append(para)
            undated_marked = undated_marked or _has_decision_marker(para)

    # недатированное содержимое
    if undated_chunks:
        undated_text = "\n".join(undated_chunks).strip()
        marked = undated_marked
        if created_during_meeting or marked or changed_in_window:
            # ТЗ §19.5 / Q2 §5.2: кандидат текущего решения. Для карточки,
            # созданной в собрании, любой текст описания написан не раньше
            # собрания; для явной маркировки на старой карточке связь с
            # текущим собранием доказывается версией в окне. Наличие
            # полезного содержимого не подменяет доказательство решения:
            # explicit_decision только при маркере.
            kind, reasons = classify_decision(
                DecisionEvidence(
                    text=undated_text,
                    explicit_decision=bool(marked),
                    belongs_to_current=bool(
                        created_during_meeting or changed_in_window
                    ),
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
        elif related_to_meeting and not (
            _looks_like_question(undated_text) or _CONTEXT_NOTE_RE.search(undated_text)
        ):
            # полезное содержимое карточки, относящейся к собранию, показываем
            # даже без доказанного момента записи: нейтрально «В карточке
            # записано…», без утверждения, что это утверждённое решение
            kind, reasons = classify_decision(
                DecisionEvidence(
                    text=undated_text,
                    explicit_decision=False,
                    belongs_to_current=False,
                    belongs_to_other=False,
                    existed_by_cutoff=None,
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
                    belongs_to="unknown",
                    evidence=Evidence(
                        kind="description_text",
                        reference=provenance,
                        detail="useful card content related to meeting; record date unknown",
                    ),
                    historical_version_available=historical_version_available,
                    kind=kind,
                    provenance_key=provenance,
                    reason_codes=reasons,
                )
            )
            out.diagnostics.append(
                "DECISION_RECORD_DATE_UNKNOWN: card content shown without proven record date"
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
        DecisionKind.DATE_UNKNOWN: "В карточке записано (дата записи не установлена)",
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
