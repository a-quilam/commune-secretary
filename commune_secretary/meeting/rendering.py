"""Рендереры канонической модели протокола (ТЗ §21, §22).

Один канонический источник — несколько представлений: строгий текст,
Markdown, Rich Message (блоки Telegram), сериализованное тело API-запроса.
Не перефразирует решения; HTML из YouGile — недоверенные входные данные
(экранирование); ссылка карточки — только достоверно построенная.
"""

from __future__ import annotations

import html as html_mod
import json
from dataclasses import dataclass

from .decisions import kind_label
from .models import Completeness, MeetingModel, ProtocolDoc, Section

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


def _format_date_human(meeting_date: str | None) -> str:
    if not meeting_date:
        return ""
    y, m, d = (int(x) for x in meeting_date.split("-"))
    return f"{d} {MONTHS_RU[m - 1]} {y} г."


def _link_or_id(card) -> str:
    """Ссылка на карточку либо идентификатор с диагностикой (ТЗ §21.3)."""
    if card.url:
        return card.url
    pid = card.public_id or card.task_uuid
    return f"{pid} (ссылка недоступна)"


def questions_by_section(model: MeetingModel) -> dict[Section, list]:
    out: dict[Section, list] = {s: [] for s in SECTION_ORDER}
    for q in model.questions:
        if q.section in out:
            out[q.section].append(q)
    return out


def _decision_lines(q) -> list[str]:
    """Строки решения вопроса: дословный текст + честная формулировка (ТЗ §19.7).

    Кандидат решения НЕ помечается словом «Решение» — только честной меткой
    (§19.5): недатированный текст карточки, созданной в собрании, не доказан
    как коллективное решение.
    """
    lines: list[str] = []
    if q.decision_kind.name == "CONFLICTING":
        lines.append("Противоречивые свидетельства о решении — см. исследовательский отчёт.")
    is_candidate = q.decision_kind.value in (
        "candidate_current_decision",
        "decision_date_unknown",
    )
    for d in q.decisions:
        if d.belongs_to == "historical":
            lines.append(f"Предыдущее решение ({d.recorded_date}): {d.text}")
        elif d.belongs_to == "current":
            if is_candidate:
                lines.append(
                    f"Кандидат записанного решения (дословно, статус не доказан): {d.text}"
                )
            else:
                lines.append(f"Решение: {d.text}")
        elif d.belongs_to == "unknown":
            lines.append(f"Записанный текст (датировка не установлена): {d.text}")
    if not q.decisions or all(d.belongs_to == "historical" for d in q.decisions):
        label = kind_label(q.decision_kind)
        if q.carried_note:
            lines.append("Вопрос перенесён")
        elif label not in ("Записанное решение",):
            lines.append(label)
    return lines


def render_strict_text(doc: ProtocolDoc) -> str:
    """Строгий протокол для коммунаров (ТЗ §21.5, §22.3)."""
    m = doc.meeting
    h = m.header
    out: list[str] = []
    out.append("СОБРАНИЕ КОММУНЫ")
    out.append(_format_date_human(m.meeting_date))
    out.append("")
    out.append(f"Ведущий: {h.host or '—'}")
    out.append(f"Присутствовали: {', '.join(h.present) if h.present else '—'}")
    out.append(f"Опоздавшие: {', '.join(h.late) if h.late else '—'}")
    out.append(f"Отсутствовали: {', '.join(h.absent) if h.absent else '—'}")
    out.append("")
    out.append(f"Начало: {h.start_time or 'не записано'}")
    out.append(f"Конец: {h.end_time or 'не записано'}")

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
        qs = sections[sec]
        if not qs:
            continue
        out.append("")
        out.append(f"{roman_n}. {titles[sec]}")
        for q in qs:
            out.append("")
            out.append(q.card.title or q.card.public_id or q.card.task_uuid)
            pid = q.card.public_id
            if pid:
                out.append(f"[{pid}] {_link_or_id(q.card)}")
            for line in _decision_lines(q):
                out.append(line)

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
    out.append(f"- Ведущий: {h.host or '—'}")
    out.append(f"- Присутствовали: {', '.join(h.present) if h.present else '—'}")
    out.append(f"- Опоздавшие: {', '.join(h.late) if h.late else '—'}")
    out.append(f"- Отсутствовали: {', '.join(h.absent) if h.absent else '—'}")
    out.append(f"- Начало: {h.start_time or 'не записано'}")
    out.append(f"- Конец: {h.end_time or 'не записано'}")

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
        qs = sections[sec]
        if not qs:
            continue
        out.append(f"## {roman_n}. {title}")
        out.append("")
        for q in qs:
            out.append(f"### {q.card.title or q.card.public_id or q.card.task_uuid}")
            pid = q.card.public_id
            if pid:
                if q.card.url:
                    out.append(f"[{pid}]({q.card.url})")
                else:
                    out.append(f"`{pid}` — ссылка недоступна")
            for line in _decision_lines(q):
                out.append(line)
            out.append("")
    out.append(_completeness_footer(m))
    return "\n".join(out).strip() + "\n"


def _completeness_footer(m: MeetingModel) -> str:
    if m.completeness is Completeness.COMPLETE:
        return ""
    lines = ["> **Ограничения документа:**"]
    if m.completeness is Completeness.PARTIAL:
        for lim in m.reconstruction_limits:
            lines.append(f"> - {lim}")
        for amb in m.ambiguities[:10]:
            lines.append(f"> - диагностика: {amb}")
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
    """Rich Message из канонической модели (ТЗ §22.1–22.3).

    Заголовки, абзацы, списки, разделители. Содержимое экранируется;
    произвольные HTML-элементы из YouGile не переносятся.
    """
    m = doc.meeting
    h = m.header
    blocks: list[dict] = []

    def block(btype: str, **kw) -> None:
        b = {"type": btype}
        b.update(kw)
        blocks.append(b)

    block("heading", text=_esc("СОБРАНИЕ КОММУНЫ"), level=1)
    block("paragraph", elements=[_esc(_format_date_human(m.meeting_date))])
    block("divider")
    header_lines = [
        f"Ведущий: {h.host or '—'}",
        f"Присутствовали: {', '.join(h.present) if h.present else '—'}",
        f"Опоздавшие: {', '.join(h.late) if h.late else '—'}",
        f"Отсутствовали: {', '.join(h.absent) if h.absent else '—'}",
        f"Начало: {h.start_time or 'не записано'}",
        f"Конец: {h.end_time or 'не записано'}",
    ]
    for line in header_lines:
        parts = line.split(":", 1)
        block(
            "paragraph",
            elements=[
                {"type": "bold", "content": _esc(parts[0] + ":")},
                _esc(parts[1] if len(parts) > 1 else ""),
            ],
        )
    block("divider")

    if m.duties:
        block("heading", text=_esc("I. Дежурные пункты"), level=2)
        for b in m.duties:
            for line in b.text.split("\n"):
                block("paragraph", elements=[_esc(line)])
        block("divider")

    sections = questions_by_section(m)
    for sec, roman_n, title in zip(
        SECTION_ORDER,
        ["II", "III", "IV"],
        ["Старые вопросы", "Перенесённые вопросы", "Новые вопросы"],
        strict=True,
    ):
        qs = sections[sec]
        if not qs:
            continue
        block("heading", text=_esc(f"{roman_n}. {title}"), level=2)
        for q in qs:
            block(
                "heading", text=_esc(q.card.title or q.card.public_id or q.card.task_uuid), level=3
            )
            pid = q.card.public_id
            if pid:
                if q.card.url:
                    block(
                        "paragraph",
                        elements=[{"type": "link", "content": _esc(pid), "url": q.card.url}],
                    )
                else:
                    block("paragraph", elements=[_esc(f"{pid} — ссылка недоступна")])
            for line in _decision_lines(q):
                block("paragraph", elements=[_esc(line)])

    chars = sum(len(json.dumps(b, ensure_ascii=False)) for b in blocks)
    exceeds = chars > RICH_LIMIT_CHARS or len(blocks) > RICH_LIMIT_BLOCKS
    rich = {"blocks": blocks}
    api_body = {
        "method": "sendRichMessage",
        "chat_id": None,  # заполняется на этапе интеграции; здесь тело без токена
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
