"""Рендереры канонической модели протокола (ТЗ §21, §22).

Один канонический источник — несколько представлений: строгий текст,
Markdown, Rich Message (блоки Telegram), сериализованное тело API-запроса.
Не перефразирует решения; HTML из YouGile — недоверенные входные данные
(экранирование); ссылка карточки — только достоверно построенная.
"""

from __future__ import annotations

import html as html_mod
import json
import re
from dataclasses import dataclass

from ..yougile.links import NO_LINK_LABEL
from .decisions import DecisionKind, kind_label
from .models import (
    Completeness,
    Disposition,
    MeetingModel,
    Membership,
    ProtocolDoc,
    Question,
    QuestionOrigin,
    Section,
)
from .readable import html_to_readable

SECTION_TITLES = {
    Section.OLD_QUESTIONS: "II. Старые вопросы",
    Section.CARRIED_QUESTIONS: "III. Перенесённые вопросы",
    Section.NEW_QUESTIONS: "IV. Новые вопросы",
}
SECTION_ORDER = [
    Section.OLD_QUESTIONS,
    Section.CARRIED_QUESTIONS,
    Section.NEW_QUESTIONS,
]

MONTHS_RU = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]


def _names_value(names: list[str], field_present: bool) -> str:
    """Пустое поле -> «—» только если поле реально присутствовало в шапке."""
    if names:
        return ", ".join(names)
    return "—" if field_present else "не записано"


def _time_value(value: str | None, raw: str | None) -> str:
    if value:
        return value
    if raw:
        return f"не распознано: {raw}"
    return "не записано"


def _header_notes(h) -> list[str]:
    """Нераспознанные блоки шапки дословно + компактное предупреждение."""
    lines: list[str] = []
    unknown = [str(b.get("line") or "") for b in h.unknown_blocks if b.get("line")]
    if unknown:
        lines.append("Примечания к шапке:")
        lines.extend(unknown)
    if any("host listed as absent" in c for c in h.conflicts):
        lines.append("Предупреждение: ведущий указан также среди отсутствующих.")
    return lines


def _format_date_human(meeting_date: str | None) -> str:
    if not meeting_date:
        return ""
    y, m, d = (int(x) for x in meeting_date.split("-"))
    return f"{d} {MONTHS_RU[m - 1]} {y} г."


UNAVAILABLE_CARD_LABEL = "Карточка недоступна (идентификатор источника скрыт)"


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_TECH_LABEL_RE = re.compile(r"^(?:tg|telegram|tg_user|user|uid|id)\s*:\s*\d+$", re.I)


def _public_label(value) -> str:
    """Drop UUIDs/technical IDs/raw numeric identifiers from public labels."""
    s = str(value or "").strip()
    if (
        _UUID_RE.fullmatch(s)
        or _TECH_LABEL_RE.fullmatch(s)
        or re.fullmatch(r"\d{5,}", s)
        or s.startswith(("yougile:", "yougile_user:"))
    ):
        return ""
    return s


def _card_label(card) -> str:
    """Человекочитаемая метка карточки: название → публичный ID → пометка."""
    return _public_label(card.title) or _public_label(card.public_id) or UNAVAILABLE_CARD_LABEL


def _safe_card_url(card, pid: str) -> str | None:
    if not pid or not card.url:
        return None
    from urllib.parse import urlsplit

    try:
        u = urlsplit(str(card.url))
        ok = bool(
            u.scheme == "https"
            and u.hostname in {"yougile.com", "ru.yougile.com", "rf.yougile.com"}
            and not u.username
            and not u.password
            and u.port is None
            and not u.query
            and re.fullmatch(r"/team/[A-Za-z0-9_-]+/?", u.path)
            and u.fragment == pid
        )
    except (TypeError, ValueError):
        return None
    return str(card.url) if ok else None


def _link_or_id(card) -> str:
    """Ссылка на карточку либо идентификатор с нейтральной подписью."""
    pid = _public_label(card.public_id)
    url = _safe_card_url(card, pid)
    if url:
        return url
    if not pid:
        return UNAVAILABLE_CARD_LABEL
    return f"{pid} — {NO_LINK_LABEL}"


def questions_by_section(model: MeetingModel) -> dict[Section, list]:
    out: dict[Section, list] = {s: [] for s in SECTION_ORDER}
    for q in model.questions:
        if q.section in out:
            out[q.section].append(q)
    return out


AGENDA_SUBSECTION_TITLE = "В повестке без зафиксированной обработки"


def _split_agenda(qs: list[Question]) -> tuple[list[Question], list[Question]]:
    """agenda_only — компактный подраздел, не полные карточки (ТЗ Q3 §B)."""
    main = [q for q in qs if q.membership is not Membership.AGENDA_ONLY]
    agenda = [q for q in qs if q.membership is Membership.AGENDA_ONLY]
    return main, agenda


def _compact_line(q: Question) -> str:
    """Компактная строка карточки: название + видимый ID/ссылка (ТЗ Q3 §B)."""
    return f"- {_card_label(q.card)} — {_link_or_id(q.card)}"


def _extra_blocks(m: MeetingModel) -> list[str]:
    """Блоки неопределённостей после трёх разделов (ТЗ Q3 §B).

    unknown origin — «Категория не подтверждена»; uncertain — «Не удалось
    подтвердить принадлежность». Нет таких карточек — блоки не выводятся.
    """
    lines: list[str] = []
    unknown = [q for q in m.questions if q.origin is QuestionOrigin.UNKNOWN]
    if unknown:
        lines.append("Категория не подтверждена:")
        for q in unknown:
            lines.append(_compact_line(q))
            lines.extend(_decision_lines(q))
    uncertain = [q for q in m.questions if q.membership is Membership.UNCERTAIN]
    if uncertain:
        lines.append("Не удалось подтвердить принадлежность:")
        for q in uncertain:
            lines.append(_compact_line(q))
            lines.extend(_decision_lines(q))
    return lines


def _decision_lines(q) -> list[str]:
    """Строки решения вопроса: дословный текст + метка класса решения (ТЗ §19.7, Q3 §B).

    Метки классов (ТЗ Q3 §B): подтверждённое — «Решение:», историческое —
    «Предыдущая запись», кандидат — «Запись в карточке (датировка не
    подтверждена)», не зафиксировано — «Решение не зафиксировано» (полный
    источник) / «Не удалось установить запись решения» (источник неполный).
    Отсутствующие необязательные поля (дата записи) не показываются.
    """
    lines: list[str] = []
    if q.decision_kind.name == "CONFLICTING":
        lines.append("Противоречивые свидетельства о решении — см. исследовательский отчёт.")
    outcome = _outcome_line(q)
    if outcome:
        lines.append(outcome)
    for d in q.decisions:
        d_kind = d.kind or q.decision_kind
        if d.belongs_to == "historical":
            when = f" ({d.recorded_date})" if d.recorded_date else ""
            lines.append(f"Предыдущая запись{when}: {html_to_readable(d.text)}")
        elif d.belongs_to == "current" and d_kind is DecisionKind.CONFIRMED_CURRENT:
            lines.append(f"Решение: {html_to_readable(d.text)}")
        else:
            # current без подтверждения и unknown: запись есть, датировка не доказана
            lines.append(
                f"Запись в карточке (датировка не подтверждена): {html_to_readable(d.text)}"
            )
    if not q.decisions or all(d.belongs_to == "historical" for d in q.decisions):
        label = _decision_class_label(q.decision_kind)
        if label:
            lines.append(label)
    return lines


# Человекочитаемые итоги состояния карточки в YouGile (ТЗ Q3 §B)
DISPOSITION_LABELS = {
    Disposition.COMPLETED: "отмечено выполненным",
    Disposition.DEFERRED: "перенесено",
    Disposition.IN_PROGRESS: "в работе",
    Disposition.WAITING: "ждёт",
    Disposition.FREE: "свободная задача",
    Disposition.DISCUSSED: "обсуждено",
}


def _outcome_line(q) -> str | None:
    """«Итог в YouGile: …» — по подтверждённому состоянию, без догадок."""
    if q.carried_note:
        return "Итог в YouGile: перенесено"
    label = DISPOSITION_LABELS.get(q.disposition)
    return f"Итог в YouGile: {label}" if label else None


def _decision_class_label(kind: DecisionKind) -> str:
    """Метка класса решения, когда текущая запись не показана (ТЗ Q3 §B)."""
    return {
        DecisionKind.NOT_RECORDED: "Решение не зафиксировано",
        DecisionKind.SOURCE_UNAVAILABLE: "Не удалось установить запись решения",
        DecisionKind.HISTORICAL: "Решение не зафиксировано (запись относится к предыдущему собранию)",
        DecisionKind.CANDIDATE_CURRENT: kind_label(kind),
        DecisionKind.DATE_UNKNOWN: kind_label(kind),
        DecisionKind.CONFLICTING: kind_label(kind),
        DecisionKind.CONFIRMED_CURRENT: "",
    }[kind]


def render_strict_text(doc: ProtocolDoc) -> str:
    """Строгий протокол для коммунаров (ТЗ §21.5, §22.3)."""
    m = doc.meeting
    h = m.header
    out: list[str] = []
    out.append("СОБРАНИЕ КОММУНЫ")
    out.append(_format_date_human(m.meeting_date))
    out.append("")
    out.append(f"Ведущий: {h.host or 'не записано'}")
    out.append(f"Присутствовали: {_names_value(h.present, h.present_field_present)}")
    out.append(f"Опоздавшие: {_names_value(h.late, h.late_field_present)}")
    out.append(f"Отсутствовали: {_names_value(h.absent, h.absent_field_present)}")
    out.append("")
    out.append(f"Начало: {_time_value(h.start_time, h.start_time_raw)}")
    out.append(f"Конец: {_time_value(h.end_time, h.end_time_raw)}")
    notes = _header_notes(h)
    if notes:
        out.append("")
        out.extend(notes)

    if m.duties:
        out.append("")
        out.append("I. Дежурные пункты")
        for b in m.duties:
            # исходный текст сохраняется; чекбоксы переводим в вид Markdown-текста
            out.append(_duty_line(b.text))

    sections = questions_by_section(m)
    romans = {"old_questions": "II", "carried_questions": "III", "new_questions": "IV"}
    titles = {
        Section.OLD_QUESTIONS: "Старые вопросы",
        Section.CARRIED_QUESTIONS: "Перенесённые вопросы",
        Section.NEW_QUESTIONS: "Новые вопросы",
    }
    for sec in SECTION_ORDER:
        roman_n = romans[sec.value]
        out.append("")
        out.append(f"{roman_n}. {titles[sec]}")
        qs = sections[sec]
        if not qs:
            out.append(_empty_section_line(m))
            continue
        main_qs, agenda_qs = _split_agenda(qs)
        for q in main_qs:
            out.append("")
            out.append(_card_label(q.card))
            pid = _public_label(q.card.public_id)
            if pid:
                out.append(f"[{pid}] {_link_or_id(q.card)}")
            for line in _decision_lines(q):
                out.append(line)
        if agenda_qs:
            out.append("")
            out.append(AGENDA_SUBSECTION_TITLE)
            for q in agenda_qs:
                out.append(_compact_line(q))
                out.extend(_decision_lines(q))

    extra = _extra_blocks(m)
    if extra:
        out.append("")
        out.extend(extra)

    footer = _completeness_footer(m)
    if footer:
        if out:
            out.append("")
        out.extend(footer.splitlines())

    return "\n".join(out).strip() + "\n"


def _duty_line(text: str) -> str:
    """Чекбокс [ ]/[x] сохраняется как фактическая отметка (ТЗ §14.2)."""
    return text


def render_markdown(doc: ProtocolDoc) -> str:
    """Markdown-представление для проверки владельцем (ТЗ §22.1)."""
    m = doc.meeting
    h = m.header
    out: list[str] = []
    out.append("# СОБРАНИЕ КОММУНЫ")
    out.append("")
    out.append(f"**{_format_date_human(m.meeting_date)}**")
    out.append("")
    out.append(f"- Ведущий: {h.host or 'не записано'}")
    out.append(f"- Присутствовали: {_names_value(h.present, h.present_field_present)}")
    out.append(f"- Опоздавшие: {_names_value(h.late, h.late_field_present)}")
    out.append(f"- Отсутствовали: {_names_value(h.absent, h.absent_field_present)}")
    out.append(f"- Начало: {_time_value(h.start_time, h.start_time_raw)}")
    out.append(f"- Конец: {_time_value(h.end_time, h.end_time_raw)}")
    notes = _header_notes(h)
    if notes:
        out.append("")
        out.extend(f"- {line}" for line in notes)

    if m.duties:
        out.append("")
        out.append("## I. Дежурные пункты")
        out.append("")
        for b in m.duties:
            out.append(b.text)
            out.append("")

    sections = questions_by_section(m)
    for sec, roman_n, title in zip(
        SECTION_ORDER,
        ["II", "III", "IV"],
        ["Старые вопросы", "Перенесённые вопросы", "Новые вопросы"],
        strict=True,
    ):
        out.append(f"## {roman_n}. {title}")
        out.append("")
        qs = sections[sec]
        if not qs:
            out.append(_empty_section_line(m))
            out.append("")
            continue
        main_qs, agenda_qs = _split_agenda(qs)
        for q in main_qs:
            out.append(f"### {_card_label(q.card)}")
            pid = _public_label(q.card.public_id)
            if pid:
                url = _safe_card_url(q.card, pid)
                if url:
                    out.append(f"[{pid}]({url})")
                else:
                    out.append(f"`{pid}` — {NO_LINK_LABEL}")
            for line in _decision_lines(q):
                out.append(line)
            out.append("")
        if agenda_qs:
            out.append(f"**{AGENDA_SUBSECTION_TITLE}**")
            out.append("")
            for q in agenda_qs:
                out.append(_compact_line(q))
                out.extend(_decision_lines(q))
            out.append("")

    extra = _extra_blocks(m)
    if extra:
        out.extend(extra)
        out.append("")
    out.append(_completeness_footer(m))
    return "\n".join(out).strip() + "\n"


def _empty_section_line(m: MeetingModel) -> str:
    """Пустой раздел — только при доказанно полном отборе (ТЗ Q3 §B).

    Полный источник: «Нет зафиксированных вопросов». Иначе полнота отбора
    не доказана — честная формулировка без утверждений об отсутствии.
    """
    if m.source_complete is True and m.completeness is Completeness.COMPLETE:
        return "Нет зафиксированных вопросов"
    return "Зафиксированных вопросов в доступных данных нет"


# Человекочитаемые формулировки диагностических кодов для протокола (ТЗ Q3 §B):
# внутренние коды в пользовательском тексте запрещены. Код вне словаря
# превращается в нейтральную фразу, а не в сырой идентификатор.
_DIAGNOSTIC_PHRASES = {
    "DECISION_NOT_FOUND": "Для части вопросов запись решения не найдена в доступных данных",
    "DECISION_VERSION_UNKNOWN": (
        "Датировка записей решений не подтверждена: историческая версия описания недоступна"
    ),
    "MEETING_HEADER_CONFLICT": "Записи шапки противоречивы; шапка приведена в текущей редакции",
    "MEETING_START_UNKNOWN": "Время начала собрания не записано",
    "MEETING_END_UNKNOWN": "Время конца собрания не записано",
    "BOUNDARY_CONFLICT": "Временные границы собрания противоречивы",
    "MEETING_DURATION_ANOMALY": "Длительность собрания аномальна; границы проверены частично",
    "HISTORY_CHAIN_CONFLICT": "История части карточек противоречива",
    "HISTORY_COVERAGE_UNKNOWN": "Полнота истории части карточек не подтверждена",
    "PREHISTORY_UNAVAILABLE": "Предыстория вопросов недоступна",
    "TASK_HISTORY_INCOMPLETE": "Истории части карточек получены не полностью",
    "SOURCE_ITEM_UNAVAILABLE": "Часть объектов источника недоступна",
    "SOURCE_UNAVAILABLE": "Источник данных был доступен не полностью",
    "DECISION_SOURCE_UNAVAILABLE": "Источник записей решений недоступен",
    "BOARD_STRUCTURE_UNAVAILABLE": "Структура доски не получена",
    "AGENDA_INCOMPLETE": "Повестка на момент начала собрания получена не полностью",
    "LEGACY_SOURCE_TIMEZONE_UNVERIFIED": "Зона времени источника не подтверждена",
}
_DIAGNOSTIC_NEUTRAL = "Часть сведений собрания не удалось подтвердить"


def _diagnostic_phrase(code: str) -> str:
    """Человекочитаемая фраза по фактической причине (ТЗ Q3 §B, дефект 15.12)."""
    base = code.split(":")[0].strip()
    return _DIAGNOSTIC_PHRASES.get(base, _DIAGNOSTIC_NEUTRAL)


def _completeness_footer(m: MeetingModel) -> str:
    """Блок ограничений без внутренних кодов и сырых данных (ТЗ Q3 §B).

    Содержание — по фактам diagnostics: каждая запись превращается в
    человекочитаемую фразу; при неподтверждённой исторической версии шапки
    добавляется краткое предупреждение о черновике.
    """
    if m.completeness is Completeness.COMPLETE and m.source_complete is True:
        return ""
    lines = ["> **Ограничения документа:**"]
    if m.source_complete is not True:
        lines.append("> - Источник данных неполон: часть сведений недоступна")
    if m.completeness is Completeness.PARTIAL:
        for code in m.ambiguities:
            lines.append(f"> - {_diagnostic_phrase(code)}")
        if m.boundaries.end is None:
            lines.append(
                "> - Время конца собрания не записано: интервал ограничен технической"
                " границей сбора (06:00 МСК)"
            )
        if m.boundaries.start is None:
            lines.append("> - Состояние на начало собрания не восстановлено")
    if m.historical_version != "as_of_verified":
        lines.append(
            "> - Черновик: часть исторических сведений недоступна. Шапка приведена"
            " в текущей редакции; точность состояния на 06:00 не подтверждена"
        )
    return "\n".join(lines) + "\n"


# ==== Rich Message (ТЗ §22) ====

# Лимиты подтверждены снимком Bot API 16.12: 32768 символов, 500 блоков.
RICH_LIMIT_CHARS = 32768
RICH_LIMIT_BLOCKS = 500


@dataclass
class RichBuild:
    rich_message: dict
    api_body: dict
    blocks_count: int
    chars: int
    exceeds_limits: bool


def _esc(text: str) -> str:
    """Экранирование HTML в тексте блоков (ТЗ §22.4)."""
    return html_mod.escape(text, quote=False)


def build_rich_message(doc: ProtocolDoc) -> RichBuild:
    """Old diagnostic/fallback Rich renderer.

    RichText nodes are literal strings (never HTML-escaped again), so `&`,
    `<`, `>` and quotes stay readable.  Kept as a safe fallback only when
    the compact renderer is rejected by the Bot API.
    """
    m = doc.meeting
    h = m.header
    blocks: list[dict] = []

    def block(btype: str, **kw) -> None:
        b = {"type": btype}
        b.update(kw)
        blocks.append(b)

    block("heading", text="СОБРАНИЕ КОММУНЫ", size=1)
    block("paragraph", text=_format_date_human(m.meeting_date))
    block("divider")
    header_lines = [
        f"Ведущий: {h.host or 'не записано'}",
        f"Присутствовали: {_names_value(h.present, h.present_field_present)}",
        f"Опоздавшие: {_names_value(h.late, h.late_field_present)}",
        f"Отсутствовали: {_names_value(h.absent, h.absent_field_present)}",
        f"Начало: {_time_value(h.start_time, h.start_time_raw)}",
        f"Конец: {_time_value(h.end_time, h.end_time_raw)}",
    ]
    for line in header_lines:
        parts = line.split(":", 1)
        text: list[object] = [{"type": "bold", "text": parts[0] + ":"}]
        rest = parts[1] if len(parts) > 1 else ""
        if rest:
            text.append(rest)
        block("paragraph", text=text)
    for line in _header_notes(h):
        block("paragraph", text=line)
    block("divider")

    if m.duties:
        block("heading", text="I. Дежурные пункты", size=2)
        for b in m.duties:
            for line in b.text.split("\n"):
                block("paragraph", text=line)
        block("divider")

    sections = questions_by_section(m)
    rendered_ids: set[int] = set()
    for sec, roman_n, title in zip(
        SECTION_ORDER,
        ["II", "III", "IV"],
        ["Старые вопросы", "Перенесённые вопросы", "Новые вопросы"],
        strict=True,
    ):
        block("heading", text=f"{roman_n}. {title}", size=2)
        qs = sections[sec]
        if not qs:
            block("paragraph", text=_empty_section_line(m))
            continue
        main_qs, agenda_qs = _split_agenda(qs)
        for q in main_qs:
            if q.origin is QuestionOrigin.UNKNOWN:
                block("paragraph", text="Категория не подтверждена:")
            if q.membership is Membership.UNCERTAIN:
                block("paragraph", text="Не удалось подтвердить принадлежность:")
            block("heading", text=_card_label(q.card), size=3)
            pid = _public_label(q.card.public_id)
            if pid:
                url = _safe_card_url(q.card, pid)
                if url:
                    block(
                        "paragraph",
                        text=[{"type": "url", "text": pid, "url": url}],
                    )
                else:
                    block("paragraph", text=f"{pid} — {NO_LINK_LABEL}")
            for line in _decision_lines(q):
                block("paragraph", text=line)
            rendered_ids.add(id(q))
        if agenda_qs:
            block("paragraph", text=[{"type": "bold", "text": AGENDA_SUBSECTION_TITLE}])
            for q in agenda_qs:
                if q.origin is QuestionOrigin.UNKNOWN:
                    block("paragraph", text="Категория не подтверждена:")
                if q.membership is Membership.UNCERTAIN:
                    block("paragraph", text="Не удалось подтвердить принадлежность:")
                block("paragraph", text=_compact_line(q))
                for line in _decision_lines(q):
                    block("paragraph", text=line)
                rendered_ids.add(id(q))

    # Questions without a recognised section are shown once with their
    # evidence, preferring the "category unknown" label if both apply.
    unplaced = [q for q in m.questions if id(q) not in rendered_ids]
    groups = [
        ("Категория не подтверждена:", [q for q in unplaced if q.origin is QuestionOrigin.UNKNOWN]),
        (
            "Не удалось подтвердить принадлежность:",
            [
                q
                for q in unplaced
                if q.origin is not QuestionOrigin.UNKNOWN and q.membership is Membership.UNCERTAIN
            ],
        ),
    ]
    placed_extra: set[int] = set()
    for label, qs in groups:
        qs = [q for q in qs if id(q) not in placed_extra]
        if not qs:
            continue
        block("paragraph", text=[{"type": "bold", "text": label}])
        for q in qs:
            block("paragraph", text=_compact_line(q))
            for line in _decision_lines(q):
                block("paragraph", text=line)
            placed_extra.add(id(q))
    other = [q for q in unplaced if id(q) not in placed_extra]
    for q in other:
        block("paragraph", text=_compact_line(q))
        for line in _decision_lines(q):
            block("paragraph", text=line)

    footer = _completeness_footer(m)
    for line in footer.splitlines():
        if line.strip():
            block("paragraph", text=line)

    chars = sum(len(json.dumps(b, ensure_ascii=False)) for b in blocks)
    exceeds = chars > RICH_LIMIT_CHARS or len(blocks) > RICH_LIMIT_BLOCKS
    rich = {"blocks": blocks}
    api_body = {
        "method": "sendRichMessage",
        "chat_id": None,
        "message_thread_id": None,
        "rich_message": rich,
    }
    return RichBuild(rich, api_body, len(blocks), chars, exceeds)


def render_rich_json(doc: ProtocolDoc) -> dict:
    """Сериализованное тело будущего API-запроса без токена (ТЗ §22.1)."""
    rb = build_rich_message(doc)
    if rb.exceeds_limits:
        # не обрезаем протокол: фиксируем превышение (ТЗ §22.2)
        rb.api_body["warnings"] = [
            f"RICH_PAYLOAD_LIMIT_EXCEEDED: chars={rb.chars} > {RICH_LIMIT_CHARS} or blocks={rb.blocks_count} > {RICH_LIMIT_BLOCKS}"
        ]
    return rb.api_body
