"""Compact protocol, page 6: native details, visible outcomes, no LLM."""

from __future__ import annotations

import re

from ..publication_blocks import bold, details, divider, heading, para, quote, rich, title_link
from ..publication_delivery import measure_message, pack_units

_CHECK = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s*(.*)$")
_TABLE_SEP = re.compile(r"^:?-{3,}:?$")
_WIDE_TABLE_NOTE = (
    "Таблица не помещается в нативный формат (больше 20 столбцов) и показана "
    "текстом; полный текст протокола приложен файлом."
)


def _md_inline(s):
    """Only recognize simple whole-line emphasis; complex markup kept literally."""
    s = str(s)
    if s.startswith("**") and s.endswith("**") and len(s) > 4:
        return bold(s[2:-2])
    if s.startswith("*") and s.endswith("*") and len(s) > 2:
        return {"type": "italic", "text": s[1:-1]}
    return s


def _parse_simple_table(text):
    lines = text.splitlines()
    if not lines or any(
        not ln.strip().startswith("|") or not ln.strip().endswith("|") or r"\|" in ln
        for ln in lines
    ):
        return None
    rows = [[c.strip() for c in ln.strip()[1:-1].split("|")] for ln in lines]
    if (
        not rows
        or len(rows) < 2
        or not rows[0]
        or any(len(r) != len(rows[0]) for r in rows)
        or not all(_TABLE_SEP.fullmatch(x) for x in rows[1])
    ):
        return None
    return rows


def _is_wide_table(text):
    rows = _parse_simple_table(text)
    if rows is not None:
        return len(rows[0]) > 20
    # Malformed/non-rectangular markdown table still cannot become a native
    # table if any source row has more than 20 cells.
    for ln in str(text).splitlines():
        s = ln.strip()
        if (
            s.startswith("|")
            and s.endswith("|")
            and r"\|" not in s
            and len(s[1:-1].split("|")) > 20
        ):
            return True
    return False


def _table(text):
    """Simple rectangular markdown table; preserve other tables verbatim."""
    rows = _parse_simple_table(text)
    if rows is None:
        return [para(text)]
    if len(rows[0]) > 20:
        return [para(_WIDE_TABLE_NOTE), para(text)]
    cells = []
    for i, row in enumerate(rows):
        if i == 1 or (i == 0 and not any(row)):
            continue
        cells.append(
            [
                {
                    "text": _md_inline(cell),
                    "align": "left",
                    "valign": "top",
                    **({"is_header": True} if i == 0 else {}),
                }
                for cell in row
            ]
        )
    if not cells:
        return [para(text)]
    return [{"type": "table", "cells": cells, "is_bordered": True, "is_compact": True}]


def _duty_blocks(duties):
    """Convert typed duty blocks. The checklist is a real checkbox list.

    Partition only explicit headings. No inferred results, no omitted text.
    Reorder the explicitly named sub-blocks as approved in page 6; the
    original strict text remains unchanged for auditing.
    """
    checklist = []
    duty = []
    teremok = []
    other = []
    mode = "other"
    n_checked = 0
    for b in duties:
        text = str(b.text)
        match = _CHECK.fullmatch(text)
        if match and b.kind == "checklist":
            val = match.group(2)
            item = {"blocks": [para(val)], "has_checkbox": True}
            if match.group(1).lower() == "x":
                item["is_checked"] = True
                n_checked += 1
            checklist.append(item)
            mode = "duty" if "проверка дежурства" in val.casefold() else "checklist"
            continue
        plain = text.strip().strip("*# ").rstrip(":").strip().casefold()
        if plain == "теремок":
            mode = "teremok"
            teremok.append(para(_md_inline(text)))
            continue
        converted = _table(text) if b.kind == "table" else [para(_md_inline(text))]
        if mode == "checklist" and checklist:
            checklist[-1]["blocks"].extend(converted)
        else:
            dest = duty if mode == "duty" else teremok if mode == "teremok" else other
            dest.extend(converted)
    out = []
    if checklist:
        out.append(
            details(
                f"Чек-лист собрания · {len(checklist)} пунктов, отмечено {n_checked}",
                [{"type": "list", "items": checklist}],
            )
        )
    if duty:
        out.append(details("Проверка дежурства", duty))
    if teremok:
        out.append(details("Теремок", teremok))
    if other:
        out.append(details("Другие дежурные записи", other))
    return out


def requires_protocol_attachment(doc) -> bool:
    """True when a duty object cannot be represented natively in Rich."""
    return any(
        b.kind == "table" and _is_wide_table(str(b.text)) for b in (doc.meeting.duties or [])
    )


def _protocol_data(doc, team_base=None):
    from ..yougile.links import task_url
    from . import rendering as r
    from .models import Completeness, Membership, QuestionOrigin

    m = doc.meeting
    h = m.header
    date_text = r._format_date_human(m.meeting_date).removesuffix(" г.")
    start = r._time_value(h.start_time, h.start_time_raw)
    end = r._time_value(h.end_time, h.end_time_raw)
    time_text = (
        f"{start}–{end}" if h.start_time and h.end_time else f"Начало: {start}; конец: {end}"
    )
    if (
        m.boundaries.start
        and m.boundaries.end
        and m.boundaries.end_known
        and not m.boundaries.anomalies
    ):
        delta = m.boundaries.end - m.boundaries.start
        mins = int(delta.total_seconds() // 60)
        if 0 <= mins < 24 * 60:
            time_text += f" ({mins // 60} ч {mins % 60:02d} мин)"
    header = [
        heading("Собрание коммуны", 1),
        para([bold(date_text), " · ", time_text]),
    ]
    header.extend(
        para([bold(label + ":"), value])
        for label, value in [
            ("Ведущий", h.host or "не записано"),
            (
                f"Присутствовали ({len(h.present)})"
                if h.present_field_present or h.present
                else "Присутствовали",
                r._names_value(h.present, h.present_field_present),
            ),
            ("Опоздавшие", r._names_value(h.late, h.late_field_present)),
            ("Отсутствовали", r._names_value(h.absent, h.absent_field_present)),
        ]
    )
    notes = r._header_notes(h)
    if any("host listed as absent" not in c for c in h.conflicts):
        notes.append(
            "Предупреждение: записи шапки противоречат друг другу; значения показаны как записаны."
        )
    header.extend(para(line) for line in notes)
    header.append(divider())

    units: list[dict] = []
    duty_title = "I. Дежурные пункты"
    units.append({"blocks": [heading(duty_title)], "section": duty_title, "opens_section": True})
    if m.duties:
        for block in _duty_blocks(m.duties):
            units.append({"blocks": [block], "section": duty_title})
    else:
        units.append({"blocks": [para("Дежурные пункты не записаны")], "section": duty_title})
    units.append({"blocks": [divider()], "section": None})

    def linked(q):
        pid = q.card.public_id
        # Only the approved team base + public ID produces a clickable URL.
        return title_link(r._card_label(q.card), task_url(team_base, pid), pid)

    def question_blocks(q):
        q_blocks: list[dict] = [para(linked(q))]
        if q.membership is Membership.AGENDA_ONLY:
            q_blocks.append(para(r.AGENDA_SUBSECTION_TITLE))
        if q.origin is QuestionOrigin.UNKNOWN:
            q_blocks.append(para("Категория вопроса не подтверждена."))
        if q.membership is Membership.UNCERTAIN:
            q_blocks.append(para("Принадлежность вопроса не подтверждена."))
        historical = []
        visible = []
        decision_lines = list(r._decision_lines(q))
        outcome_idx = next(
            (i for i, line in enumerate(decision_lines) if line.startswith("Итог в YouGile: ")),
            None,
        )
        if outcome_idx is not None:
            outcome = decision_lines.pop(outcome_idx).removeprefix("Итог в YouGile: ")
            outcome = outcome[:1].upper() + outcome[1:]
            if decision_lines and decision_lines[-1].startswith(
                ("Решение не зафиксировано", "Не удалось установить запись решения")
            ):
                outcome += " · " + decision_lines.pop()
            visible.append(para(outcome))
        for line in decision_lines:
            if line.startswith("Предыдущая запись") and ": " in line:
                label, txt = line.split(": ", 1)
                historical.append(details(label, [quote(txt)]))
            elif line.startswith(("Решение: ", "Запись в карточке (датировка не подтверждена): ")):
                label, txt = line.split(": ", 1)
                visible += [para(label + ":"), quote(txt)]
            else:
                visible.append(para(line.removeprefix("Итог в YouGile: ")))
        q_blocks.extend(visible)
        q_blocks.extend(historical)
        return q_blocks

    sections = r.questions_by_section(m)
    rendered_ids: set[int] = set()
    for sec in r.SECTION_ORDER:
        sec_title = r.SECTION_TITLES[sec]
        qs = sections[sec]
        if not qs:
            units.append(
                {
                    "blocks": [heading(sec_title), para(r._empty_section_line(m))],
                    "section": sec_title,
                    "opens_section": True,
                }
            )
            continue
        units.append({"blocks": [heading(sec_title)], "section": sec_title, "opens_section": True})
        prev_kind = None
        for q in qs:
            if q.membership is Membership.AGENDA_ONLY:
                kind = "agenda"
            elif q.origin is QuestionOrigin.UNKNOWN or q.membership is Membership.UNCERTAIN:
                kind = "uncertain"
            else:
                kind = "main"
            if kind == "agenda" and prev_kind != "agenda":
                units.append(
                    {"blocks": [para(bold(r.AGENDA_SUBSECTION_TITLE))], "section": sec_title}
                )
            elif kind == "uncertain" and prev_kind != "uncertain":
                units.append(
                    {
                        "blocks": [
                            para(bold("Не удалось подтвердить категорию или принадлежность"))
                        ],
                        "section": sec_title,
                    }
                )
            q_blocks = question_blocks(q)
            continuation = [
                b
                for b in q_blocks
                if isinstance(b, dict) and b.get("type") not in ("blockquote", "details")
            ]
            units.append(
                {
                    "blocks": q_blocks,
                    "section": sec_title,
                    "repeat": q_blocks[0],
                    "continue_repeat": continuation,
                }
            )
            rendered_ids.add(id(q))
            prev_kind = kind

    # Questions outside the three known sections still appear once, with their
    # evidence and link, instead of being dropped or duplicated in diagnostics.
    remaining = [q for q in m.questions if id(q) not in rendered_ids]
    if remaining:
        units.append(
            {"blocks": [para(bold("Вопросы вне подтверждённых разделов"))], "section": None}
        )
        for q in remaining:
            q_blocks = question_blocks(q)
            continuation = [
                b
                for b in q_blocks
                if isinstance(b, dict) and b.get("type") not in ("blockquote", "details")
            ]
            units.append(
                {
                    "blocks": q_blocks,
                    "section": None,
                    "repeat": q_blocks[0],
                    "continue_repeat": continuation,
                }
            )

    footer: list[dict] = []
    raw_footer = r._completeness_footer(m)
    if raw_footer:
        # Never hide the main caveat; actual diagnostic prose is retained below.
        if m.source_complete is not True:
            footer.append(para("Внимание: часть сведений недоступна — протокол неполный."))
        if m.historical_version != "as_of_verified":
            footer.append(para("Внимание: историческая версия данных не подтверждена."))
        if m.completeness is Completeness.PARTIAL:
            footer.append(para("Внимание: не все сведения удалось подтвердить."))
        lines = [
            ln.removeprefix("> ").removeprefix("- ").strip("*")
            for ln in raw_footer.splitlines()
            if ln.strip()
        ]
        footer.append(details("Ограничения источника", [para(ln) for ln in lines]))
    elif m.historical_version != "as_of_verified":
        footer.append(para("Внимание: историческая версия данных не подтверждена."))
    return header, units, footer, date_text, time_text


def _full_blocks(header, units, footer):
    blocks = list(header)
    for unit in units:
        blocks.extend(unit["blocks"])
    blocks.extend(footer)
    return blocks


def build_compact_rich_message(doc, *, team_base=None):
    """Same ProtocolDoc as strict text; only the presentation changes."""
    from . import compact_publication as _self  # noqa: F401  (keeps legacy callers)
    from . import rendering as r

    header, units, footer, _date_text, _time_text = _protocol_data(doc, team_base)
    message = rich(_full_blocks(header, units, footer))
    measured = measure_message(message)
    count = measured["blocks"]
    chars = measured["chars"]
    body = {
        "method": "sendRichMessage",
        "chat_id": None,
        "message_thread_id": None,
        "rich_message": message,
    }
    return r.RichBuild(message, body, count, chars, bool(measured["errors"]))


def build_compact_rich_parts(doc, *, team_base=None) -> list[dict]:
    """Split a large protocol by sections/questions/details without loss."""
    header, units, footer, date_text, time_text = _protocol_data(doc, team_base)
    if not measure_message(rich(_full_blocks(header, units, footer)))["errors"]:
        return [rich(_full_blocks(header, units, footer))]
    return pack_units(
        header,
        units,
        footer,
        continuation_factory=lambda tag: [
            heading(f"Собрание коммуны — продолжение {tag}", 1),
            para([bold(date_text), " · ", time_text]),
        ],
    )


def build_full_rich_message(doc, *, team_base=None):
    """Return the unsplit message for diagnostics; dispatch uses split parts."""
    header, units, footer, _date_text, _time_text = _protocol_data(doc, team_base)
    return rich(_full_blocks(header, units, footer))
