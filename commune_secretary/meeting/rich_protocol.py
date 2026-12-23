"""Rich protocol §5 presentation and matching strict text for Horsec 0.2.5.

Pure functions only: callers (card 5 / dispatch) pass an already built
``ProtocolDoc`` plus optional digests and per-card ``CardCoverage``.  The same
rules are used for Rich and strict text:

* clickable card title (approved YouGile URL only);
* one meaning sentence (digest or deterministic extractive fallback);
* separate «Решение:» for a confirmed current decision;
* status / owner only when relevant;
* «Подробнее» details with the original records, dates and native tables;
* a thin divider between questions;
* NO per-question service labels («Решение не зафиксировано», «Категория вопроса
  не подтверждена» etc.) — uncertain/agenda questions are grouped under shared
  headings instead;
* ONE common warning about substantial source incompleteness computed from
  per-card ``CardCoverage``;
* splitting via ``publication_delivery.pack_units`` without text loss.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, cast

from ..protocol_core import readable_blocks
from ..publication_adapter import SourceRecord, question_blocks
from ..publication_blocks import (
    bold,
    details,
    divider,
    heading,
    para,
    rich,
    title_link,
    visible_text,
)
from ..publication_delivery import measure_message, pack_units
from ..yougile.links import task_url
from ..yougile.models import CardCoverage
from . import compact_publication as _compact
from . import rendering as r
from .digest import (
    _decision_provenance,
    _flat,
    _strip_decision_prefix,
    evidence_from_question,
    extractive_digest,
)
from .models import Completeness, DecisionKind, Membership, Question, QuestionOrigin
from .readable import html_to_readable

STATUS_STICKER_UUID = "e4602ef0-0728-4e72-a9f3-f4f3af31811d"
OWNER_STICKER_UUID = "067b1910-403f-481f-84a5-2bcc1438ca4d"
DUTY_TITLE = "I. Дежурные пункты"
UNCERTAIN_HEADING = "Не удалось подтвердить категорию или принадлежность"
OUTSIDE_SECTIONS_HEADING = "Вопросы вне подтверждённых разделов"
COVERAGE_WARNING = (
    "Внимание: сведения источника получены не полностью — протокол может быть неполным."
)
SOURCE_WARNING = "Внимание: часть сведений недоступна — протокол неполный."
PARTIAL_WARNING = "Внимание: не все сведения удалось подтвердить."
HISTORICAL_WARNING = "Внимание: историческая версия данных не подтверждена."
CONFLICT_NOTE = "Противоречивые свидетельства о решении — см. исходные записи."
AMBIGUOUS_PREFIX = "Запись в карточке (датировка не подтверждена): "
_SEP_CELL = re.compile(r":?-{3,}:?")
_MD_MARKS = re.compile(r"[*_]+")


# ---------------------------------------------------------------------------
# public contract helpers
# ---------------------------------------------------------------------------


def question_digest_key(question: Question) -> str:
    """Key under which card 5 stores a digest for this question."""
    return str(question.card.task_uuid or question.card.public_id or "")


def question_evidence(
    question: Question,
    *,
    before: str | None = None,
    before_known: bool = False,
    description_provenance: str = "unknown",
    include_title: bool = True,
) -> list[SourceRecord]:
    """Evidence for a question (hybrid full + changed records, decisions)."""
    return evidence_from_question(
        question,
        before=before,
        before_known=before_known,
        description_provenance=description_provenance,
        include_title=include_title,
    )


def _coverage_cards(
    coverage: Mapping[str, CardCoverage] | Iterable[CardCoverage] | None,
) -> list[CardCoverage]:
    if coverage is None:
        return []
    if isinstance(coverage, Mapping):
        return [v for v in coverage.values() if isinstance(v, CardCoverage)]
    return [c for c in coverage if isinstance(c, CardCoverage)]


def _card_incomplete(card: CardCoverage) -> bool:
    if card.errors:
        return True
    return not (
        card.card_fetched
        and card.description_available
        and card.chat_available
        and card.history_fetched
        and card.interval_covered
    )


def coverage_warning(
    coverage: Mapping[str, CardCoverage] | Iterable[CardCoverage] | None,
    *,
    source_incomplete: bool = False,
) -> str | None:
    """One common warning text if source coverage is substantially incomplete."""
    cards = _coverage_cards(coverage)
    if cards and any(_card_incomplete(c) for c in cards):
        return COVERAGE_WARNING
    if source_incomplete:
        return SOURCE_WARNING
    if cards and not all(c.card_fetched for c in cards):
        return COVERAGE_WARNING
    return None


def _common_warning(
    model: Any,
    coverage: Mapping[str, CardCoverage] | Iterable[CardCoverage] | None,
) -> str | None:
    parts: list[str] = []
    warning = coverage_warning(coverage, source_incomplete=model.source_complete is False)
    if warning:
        parts.append(warning)
    elif model.completeness is Completeness.PARTIAL:
        parts.append(PARTIAL_WARNING)
    if model.historical_version != "as_of_verified":
        parts.append(HISTORICAL_WARNING)
    return " ".join(parts) or None


def _digest_lookup(
    question: Question,
    digests: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if not digests:
        return None
    for key in (question.card.task_uuid, question.card.public_id):
        if key and key in digests:
            value = digests[key]
            if hasattr(value, "digest"):
                value = value.digest
            if isinstance(value, Mapping) and "digest" in value:
                inner = value["digest"]
                if isinstance(inner, Mapping):
                    value = inner
            if isinstance(value, Mapping) and _flat(value.get("summary") or ""):
                return dict(value)
    return None


def _status_text(question: Question) -> str | None:
    stickers = question.card.stickers or {}
    disposition = r.DISPOSITION_LABELS.get(question.disposition)
    stored = _clean_sticker(stickers.get(STATUS_STICKER_UUID)) if disposition is None else ""
    status = disposition or stored
    owner = _clean_sticker(stickers.get(OWNER_STICKER_UUID))
    if status and owner:
        return f"{status} · {owner}"
    if status:
        return status
    if owner:
        return f"Ответственный: {owner}"
    return None


def _clean_sticker(value: Any) -> str:
    if not value:
        return ""
    parts = [r._public_label(p.strip()) for p in str(value).split("+")]
    return ", ".join(p for p in parts if p)


def _confirmed_decision(question: Question) -> str | None:
    texts = []
    for decision in question.decisions:
        if _decision_provenance(decision, question) != "current":
            continue
        text = _flat(html_to_readable(decision.text))
        if text and text not in texts:
            texts.append(text)
    return "; ".join(texts) or None


def _material_note(question: Question) -> str | None:
    notes: list[str] = []
    ambiguous: list[str] = []
    decision_kind = question.decision_kind
    if (
        decision_kind == DecisionKind.CONFLICTING
        or any((d.kind or decision_kind) == DecisionKind.CONFLICTING for d in question.decisions)
    ):
        notes.append(CONFLICT_NOTE)
    for decision in question.decisions:
        kind = decision.kind or decision_kind
        if kind == DecisionKind.CONFLICTING:
            continue
        if _decision_provenance(decision, question) == "unknown":
            text = _flat(html_to_readable(decision.text))
            if text and text not in ambiguous:
                ambiguous.append(text)
    if ambiguous:
        notes.append(AMBIGUOUS_PREFIX + "; ".join(ambiguous))
    return " ".join(notes) or None


def _parse_table_cells(line: str) -> list[str] | None:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    parts = [p.strip() for p in s.split("|")]
    if len(parts) < 2:
        return None
    return [_MD_MARKS.sub("", p).strip() for p in parts]


def _parse_table(lines: list[str]) -> list[list[str]] | None:
    if len(lines) < 3:
        return None
    rows = [_parse_table_cells(line) for line in lines]
    if any(row is None for row in rows):
        return None
    width = len(rows[0])  # type: ignore[arg-type]
    if width < 2 or any(len(row) != width for row in rows):  # type: ignore[arg-type]
        return None
    separator = rows[1]
    if not separator or not all(_SEP_CELL.fullmatch(cell) for cell in separator):  # type: ignore[union-attr]
        return None
    table_rows = [rows[0], *rows[2:]]  # type: ignore[list-item]
    if len(table_rows) < 2:
        return None
    return table_rows  # type: ignore[return-value]


def _source_entries(question: Question) -> list[tuple[str, Any]]:
    """Original records, dates and tables for the «Подробнее» details."""
    decisions: list[tuple[Any, str, str, DecisionKind]] = []
    decision_norms: set[str] = set()
    for decision in question.decisions:
        text = _flat(html_to_readable(decision.text))
        if not text:
            continue
        provenance = _decision_provenance(decision, question)
        kind = decision.kind or question.decision_kind
        decisions.append((decision, text, provenance, kind))
        decision_norms.add(_flat(_strip_decision_prefix(text)))

    description = [
        line
        for line in readable_blocks(question.card.description)
        if _flat(_strip_decision_prefix(line)) not in decision_norms
    ]
    entries: list[tuple[str, Any]] = []
    i = 0
    while i < len(description):
        j = i
        while j < len(description) and "|" in description[j]:
            j += 1
        run = description[i:j]
        table = _parse_table(run)
        if table is not None:
            entries.append(("table", table))
            i = j
            continue
        entries.append(("text", description[i]))
        i += 1

    for decision, text, provenance, kind in decisions:
        date = decision.recorded_date
        if provenance == "current":
            label = f"Запись от {date}" if date else "Решение"
        elif provenance == "historical":
            label = f"Предыдущая запись ({date})" if date else "Предыдущая запись"
        elif kind == DecisionKind.CONFLICTING:
            label = f"Противоречивая запись от {date}" if date else "Противоречивая запись"
        elif date:
            label = f"Запись в карточке (датировка не подтверждена, {date})"
        else:
            label = "Запись в карточке (датировка не подтверждена)"
        entries.append(("text", f"{label}: {text}"))
    return entries


def _entry_plain(entries: list[tuple[str, Any]]) -> list[str]:
    lines: list[str] = []
    for kind, value in entries:
        if kind == "text":
            lines.append(str(value))
        else:
            lines.extend(" | ".join(row) for row in value)
    return lines


def _entry_nodes(entries: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for kind, value in entries:
        if kind == "text":
            nodes.append(para(str(value)))
            continue
        cells = [
            [
                {
                    "text": cell,
                    "align": "left",
                    "valign": "top",
                    **({"is_header": True} if i == 0 else {}),
                }
                for cell in row
            ]
            for i, row in enumerate(value)
        ]
        nodes.append(
            {"type": "table", "cells": cells, "is_bordered": True, "is_compact": True}
        )
    return nodes


def _title_rich(question: Question, team_base: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
    pid = question.card.public_id
    url = task_url(team_base, pid) or r._safe_card_url(question.card, pid or "")
    node = title_link(r._card_label(question.card), url, pid)
    return node, para(node)


def _title_strict(question: Question, team_base: str | None) -> str:
    pid = question.card.public_id
    label = r._card_label(question.card)
    url = task_url(team_base, pid) or r._safe_card_url(question.card, pid or "")
    if url:
        return f"— {label} — {url}"
    if pid and r._public_label(pid):
        return f"— {label} ({pid})"
    return f"— {label}"


def _question_view(
    question: Question,
    *,
    digests: Mapping[str, Any] | None,
    team_base: str | None,
) -> dict[str, Any]:
    evidence = question_evidence(question)
    digest = _digest_lookup(question, digests)
    if digest is None:
        digest = extractive_digest(evidence, title=r._card_label(question.card))
    summary = _flat(digest.get("summary") or "")
    decision = _confirmed_decision(question)
    status = _status_text(question)
    material_note = _material_note(question)
    entries = _source_entries(question)
    title_node, title_para = _title_rich(question, team_base)
    return {
        "title_node": title_node,
        "title_para": title_para,
        "title_strict": _title_strict(question, team_base),
        "summary": summary,
        "decision": decision,
        "status": status,
        "material_note": material_note,
        "entries": entries,
        "source_plain": _entry_plain(entries),
        "source_nodes": _entry_nodes(entries),
    }


def _question_blocks(
    question: Question,
    *,
    digests: Mapping[str, Any] | None,
    team_base: str | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    view = _question_view(question, digests=digests, team_base=team_base)
    summary = view["summary"]
    decision = view["decision"]
    source_plain = view["source_plain"]
    blocks = question_blocks(
        title_node=view["title_node"],
        summary=summary or None,
        decision=decision,
        status=view["status"],
        material_note=view["material_note"],
        source_texts=source_plain or None,
    )
    if decision and _flat(decision) == _flat(summary or ""):
        # question_blocks suppresses an identical decision; §5 still wants a
        # separate «Решение:» paragraph, so keep both explicitly.
        blocks.insert(2, para([bold("Решение: "), decision]))
    if view["source_nodes"]:
        for idx, block in enumerate(blocks):
            if block.get("type") == "details":
                blocks[idx] = details("Подробнее", view["source_nodes"])
                break
    return blocks, view


# ---------------------------------------------------------------------------
# shared layout (same rules for Rich and strict text)
# ---------------------------------------------------------------------------


def _layout(model: Any):
    """Yield shared section/subheading/question markers for both renderers."""
    sections = r.questions_by_section(model)
    rendered: set[int] = set()
    for section in r.SECTION_ORDER:
        title = r.SECTION_TITLES[section]
        questions = sections[section]
        yield ("section", title)
        if not questions:
            yield ("empty", r._empty_section_line(model))
            continue
        previous: str | None = None
        for question in questions:
            if question.membership is Membership.AGENDA_ONLY:
                kind = "agenda"
            elif question.origin is QuestionOrigin.UNKNOWN or question.membership is Membership.UNCERTAIN:
                kind = "uncertain"
            else:
                kind = "main"
            if kind == "agenda" and previous != "agenda":
                yield ("sub", r.AGENDA_SUBSECTION_TITLE)
            elif kind == "uncertain" and previous != "uncertain":
                yield ("sub", UNCERTAIN_HEADING)
            yield ("question", question)
            rendered.add(id(question))
            previous = kind
    remaining = [q for q in model.questions if id(q) not in rendered]
    if remaining:
        yield ("sub", OUTSIDE_SECTIONS_HEADING)
        for question in remaining:
            yield ("question", question)


def _time_text(model: Any) -> str:
    header = model.header
    start = r._time_value(header.start_time, header.start_time_raw)
    end = r._time_value(header.end_time, header.end_time_raw)
    if header.start_time_note:
        start = f"{start} ({header.start_time_note})"
    if header.end_time_note:
        end = f"{end} ({header.end_time_note})"
    text = (
        f"{start}–{end}"
        if header.start_time and header.end_time
        else f"Начало: {start}; конец: {end}"
    )
    if (
        model.boundaries.start
        and model.boundaries.end
        and model.boundaries.end_known
        and not model.boundaries.anomalies
    ):
        delta = model.boundaries.end - model.boundaries.start
        minutes = int(delta.total_seconds() // 60)
        if 0 <= minutes < 24 * 60:
            text += f" ({minutes // 60} ч {minutes % 60:02d} мин)"
    return text


def _header_values(model: Any) -> tuple[str, str, list[tuple[str, str]], list[str]]:
    header = model.header
    date_text = r._format_date_human(model.meeting_date).removesuffix(" г.")
    time_text = _time_text(model)
    fields = [
        ("Ведущий", header.host or "не записано"),
        (
            f"Присутствовали ({len(header.present)})"
            if header.present_field_present or header.present
            else "Присутствовали",
            r._names_value(header.present, header.present_field_present),
        ),
        ("Опоздавшие", r._names_value(header.late, header.late_field_present)),
        ("Отсутствовали", r._names_value(header.absent, header.absent_field_present)),
    ]
    notes = list(r._header_notes(header))
    if any("host listed as absent" not in c for c in header.conflicts):
        notes.append(
            "Предупреждение: записи шапки противоречат друг другу; значения показаны как записаны."
        )
    return date_text, time_text, fields, notes


def _footer_lines(model: Any) -> list[str]:
    raw = r._completeness_footer(model)
    if not raw:
        return []
    lines = []
    for line in raw.splitlines():
        cleaned = line.removeprefix("> ").removeprefix("- ").strip().strip("*").strip()
        if not cleaned or cleaned.startswith("Ограничения документа"):
            continue
        if cleaned.startswith(("Источник данных неполон", "Черновик:")):
            continue
        lines.append(cleaned)
    return lines


# ---------------------------------------------------------------------------
# Rich (§5)
# ---------------------------------------------------------------------------


def build_rich_units(
    doc: Any,
    *,
    digests: Mapping[str, Any] | None = None,
    coverage: Mapping[str, CardCoverage] | Iterable[CardCoverage] | None = None,
    team_base: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(header_blocks, units, footer_blocks)`` for packing/diagnostics."""
    model = doc.meeting
    date_text, time_text, fields, notes = _header_values(model)
    header: list[dict[str, Any]] = [
        heading("Собрание коммуны", 1),
        para([bold(date_text), " · ", time_text]),
    ]
    header.extend(para([bold(label + ":"), f" {value}"]) for label, value in fields)
    header.extend(para(line) for line in notes)
    warning = _common_warning(model, coverage)
    if warning:
        header.append(para(warning))
    header.append(divider())

    units: list[dict[str, Any]] = []
    units.append(
        {"blocks": [heading(DUTY_TITLE)], "section": DUTY_TITLE, "opens_section": True}
    )
    if model.duties:
        for block in _compact._duty_blocks(model.duties):
            units.append({"blocks": [block], "section": DUTY_TITLE})
    else:
        units.append(
            {"blocks": [para("Дежурные пункты не записаны")], "section": DUTY_TITLE}
        )

    current_section: str | None = None
    for kind, value in _layout(model):
        if kind == "section":
            current_section = str(value)
            units.append(
                {
                    "blocks": [heading(str(value))],
                    "section": current_section,
                    "opens_section": True,
                }
            )
        elif kind == "sub":
            units.append(
                {
                    "blocks": [para(bold(str(value)))],
                    "section": current_section,
                }
            )
        elif kind == "empty":
            units.append(
                {"blocks": [para(str(value))], "section": current_section}
            )
        else:
            question = cast(Question, value)
            blocks, view = _question_blocks(question, digests=digests, team_base=team_base)
            units.append(
                {
                    "blocks": blocks,
                    "section": current_section,
                    "repeat": view["title_para"],
                    "_question": True,
                }
            )

    footer: list[dict[str, Any]] = []
    lines = _footer_lines(model)
    if lines:
        footer.append(details("Ограничения источника", [para(line) for line in lines]))

    question_positions = [i for i, unit in enumerate(units) if unit.get("_question")]
    last_question = question_positions[-1] if question_positions else -1
    cleaned: list[dict[str, Any]] = []
    for i, unit in enumerate(units):
        is_question = bool(unit.pop("_question", False))
        cleaned.append(unit)
        if is_question and i != last_question:
            cleaned.append({"blocks": [divider()], "section": None})
    return header, cleaned, footer


def build_full_rich_message(
    doc: Any,
    *,
    digests: Mapping[str, Any] | None = None,
    coverage: Mapping[str, CardCoverage] | Iterable[CardCoverage] | None = None,
    team_base: str | None = None,
) -> dict[str, Any]:
    """Unsplit Rich message (diagnostics / tests)."""
    header, units, footer = build_rich_units(
        doc, digests=digests, coverage=coverage, team_base=team_base
    )
    blocks = list(header)
    for unit in units:
        blocks.extend(unit["blocks"])
    blocks.extend(footer)
    return rich(blocks)


def build_rich_protocol(
    doc: Any,
    *,
    digests: Mapping[str, Any] | None = None,
    coverage: Mapping[str, CardCoverage] | Iterable[CardCoverage] | None = None,
    team_base: str | None = None,
) -> list[dict[str, Any]]:
    """Return one or more Rich messages, split by ``pack_units`` without loss."""
    header, units, footer = build_rich_units(
        doc, digests=digests, coverage=coverage, team_base=team_base
    )
    full = list(header)
    for unit in units:
        full.extend(unit["blocks"])
    full.extend(footer)
    message = rich(full)
    if not measure_message(message)["errors"]:
        return [message]
    model = doc.meeting
    date_text = r._format_date_human(model.meeting_date).removesuffix(" г.")
    time_text = _time_text(model)

    def continuation(tag: str) -> list[dict[str, Any]]:
        return [
            heading(f"Собрание коммуны — продолжение {tag}", 1),
            para([bold(date_text), " · ", time_text]),
        ]

    return pack_units(header, units, footer, continuation_factory=continuation)


# ---------------------------------------------------------------------------
# strict text (identical rules and wording)
# ---------------------------------------------------------------------------


def render_digest_strict_text(
    doc: Any,
    *,
    digests: Mapping[str, Any] | None = None,
    coverage: Mapping[str, CardCoverage] | Iterable[CardCoverage] | None = None,
    team_base: str | None = None,
) -> str:
    """Strict text with the same §5 rules as the Rich protocol."""
    model = doc.meeting
    date_text, time_text, fields, notes = _header_values(model)
    lines: list[str] = ["Собрание коммуны", f"{date_text} · {time_text}"]
    lines.extend(f"{label}: {value}" for label, value in fields)
    lines.extend(notes)
    warning = _common_warning(model, coverage)
    if warning:
        lines.append(warning)
    lines.append("")

    lines.append(DUTY_TITLE)
    if model.duties:
        for block in _compact._duty_blocks(model.duties):
            lines.extend(
                line
                for line in visible_text(block).splitlines()
                if line.strip() != _compact._WIDE_TABLE_NOTE
            )
    else:
        lines.append("Дежурные пункты не записаны")
    lines.append("")

    for kind, value in _layout(model):
        if kind == "section":
            lines.append(f"## {value}")
        elif kind == "sub":
            lines.append(f"**{value}**")
        elif kind == "empty":
            lines.append(str(value))
        else:
            question = cast(Question, value)
            view = _question_view(question, digests=digests, team_base=team_base)
            lines.append(view["title_strict"])
            if view["summary"]:
                lines.append(view["summary"])
            if view["decision"]:
                lines.append(f"Решение: {view['decision']}")
            if view["status"]:
                lines.append(view["status"])
            if view["material_note"]:
                lines.append(view["material_note"])
            if view["source_plain"]:
                lines.append("Подробнее:")
                lines.extend(f"  {line}" for line in view["source_plain"])
            lines.append("")

    footer_lines = _footer_lines(model)
    if footer_lines:
        lines.append("Ограничения источника:")
        lines.extend(f"  {line}" for line in footer_lines)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
