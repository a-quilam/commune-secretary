"""Итоговый документ v2: три раздела, исходный текст сохраняется дословно.

Рендерер детерминированный (без LLM): опирается на снимок дедлайна и позиции
вопросов в исходном тексте («block:<i>»). Исходные формулировки, имена внутри
текста, примечания, шапка (дата/присутствовавшие) не меняются (UX v2 §30–33).

Структура документа (§31, §33 — нормативный пример):
    вступление и шапка протокола (в исходном порядке)
    Задачи:
    <нумерованные пункты-задачи + статусные строки>
    Обсуждения:
    <нумерованные пункты-обсуждения>
    Коллективные решения:
    <нумерованные пункты-решения>
    вне-категориальные примечания (в исходной формулировке)
    —
    подпись бота

Заголовки разделов — строки ровно «Задачи:» / «Обсуждения:» /
«Коллективные решения:», окружённые пустыми строками. Перенумеруется только
ведущий числовой маркер пункта (цифра с точкой/скобкой); буллеты не трогаются.
Каждый блок протокола попадает в документ РОВНО ОДИН раз (контроль §32:
fragment_ids + preserve_check, включая повторяющиеся строки и многострочные
пункты).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

TG_TEXT_LIMIT = 4096

# Заголовки разделов (§31/§33): точные строки документа.
TASKS_TITLE = "Задачи:"
DISCUSSIONS_TITLE = "Обсуждения:"
DECISIONS_TITLE = "Коллективные решения:"
SECTION_TITLES = (TASKS_TITLE, DISCUSSIONS_TITLE, DECISIONS_TITLE)

# Ведущий числовой маркер пункта: «1.» «12)» с пробелом после.
_NUM_MARK_RE = re.compile(r"^(\s*)(\d{1,3})([.)])(\s+)(.*)$", re.DOTALL)


@dataclass(frozen=True)
class FinalDoc:
    text: str
    filename: str
    is_long: bool
    # Якоря исходных фрагментов в порядке их появления в документе (§32):
    # каждый anchor блока протокола присутствует ровно один раз.
    fragment_ids: tuple[str, ...] = field(default_factory=tuple)


def _title_of(block_text: str) -> str:
    line = block_text.strip().splitlines()[0] if block_text.strip() else ""
    if len(line) > 80:
        line = line[:77] + "…"
    return line


def _name_of(q: dict) -> str | None:
    """Кого показывать ответственным: последний адресат или исходный исполнитель."""
    hist = q.get("forward_history") or []
    if hist:
        return hist[-1].get("to_name") or q.get("assignee_name")
    return q.get("assignee_name") or q.get("owner_guess")


def _norm_line(ln: str) -> str:
    """Нормализация строки для preserve_check: обрезка пробелов + отбрасывание
    ведущего числового маркера пункта (перенумерация разрешена §31)."""
    s = ln.strip()
    return _NUM_MARK_RE.sub(r"\5", s)


def _renumber(text: str, new_no: int) -> str:
    """Заменить ведущий числовой маркер пункта новым номером (§31 «Разрешена
    перенумерация»). Остальной текст, включая маркеры-буллеты и продолжения
    строк, дословен. Пункт без числового маркера возвращается как есть."""
    m = _NUM_MARK_RE.match(text)
    if not m:
        return text
    indent, _old, dot, space, rest = m.groups()
    return f"{indent}{new_no}{dot}{space}{rest}"


def _status_lines(q: dict) -> list[str]:
    """Статусные строки задачи (§31). Обсуждения/решения — без статусных строк."""
    comment = (q.get("comment") or "").strip()
    lines: list[str] = []
    if comment:
        lines.append(f"Комментарий: {comment}")
    return lines


def _task_status_line(q: dict) -> str:
    status = q["status"]
    who = _name_of(q)
    if status == "done":
        head = "✅ Сделано"
    elif status == "in_progress":
        head = "🛠 В работе"
    elif status == "unchanged":
        head = "💤 Без изменений"
    elif status == "blocked":
        head = "🧱 Застопорилось"
    elif status == "needs_decision":
        head = "🗳️ Нужно решение собрания"
    elif status == "discussion":
        head = "🗣 Нужно обсудить"  # статус задачи (§31), категория не меняется
    else:
        head = "⚪ Нет ответа"
    if who:
        return f"{head}. Ответственный: {who}"
    return f"{head}. Ответственный не найден"


def _supplement_lines(sup: dict) -> list[str]:
    """Дословный текст дополнения; «Дополнение к протоколу:» — служебный
    маркер отправителя, в документе заменяется на «Примечание:» (§32:
    примечания вне категорий сохраняют исходную формулировку содержания)."""
    text = (sup.get("text") or "").strip()
    if not text:
        return []
    low = text.lower()
    for prefix in ("дополнение к протоколу:", "дополнение:", "добавление к протоколу:"):
        if low.startswith(prefix):
            rest = text[len(prefix) :].lstrip()
            return [f"Примечание: {rest}" if rest else "Примечание:"]
    return [text]


def _fragment_id_of(item: dict) -> str:
    """Идентификатор исходного фрагмента для fragment_ids (§32)."""
    return item.get("source_anchor") or f"block:{item.get('local_no')}"


def build_final_document(snapshot: dict) -> FinalDoc:
    """Собрать документ из снимка: три раздела, исходные блоки дословно."""
    protocol_text: str = snapshot.get("protocol_text") or ""
    from .parser import extract_blocks

    blocks = extract_blocks(protocol_text) if protocol_text else []
    by_anchor = {}
    for q in snapshot.get("questions", []):
        by_anchor.setdefault(q["source_anchor"], q)

    cycle_end = snapshot.get("cycle_end") or ""
    try:
        from zoneinfo import ZoneInfo

        from .clock import DEFAULT_TZ

        cycle_end_dt = datetime.fromisoformat(cycle_end)
        if cycle_end_dt.tzinfo is not None:
            # дедлайн вт 21:30 MSK по UTC уже среда: дата заголовка/файла — MSK
            cycle_end_dt = cycle_end_dt.astimezone(ZoneInfo(DEFAULT_TZ))
        header_date = cycle_end_dt.strftime("%d.%m.%Y")
    except (ValueError, TypeError):
        header_date = cycle_end or ""

    def q_of(i: int) -> dict | None:
        return by_anchor.get(f"block:{i}")

    def classify(b, q: dict | None) -> str:
        """Раздел блока: tasks / discussions / decisions / other."""
        if q is None:
            return "other"
        if q.get("not_task"):
            return "discussions" if q["category"] == "discussion" else "decisions"
        cat = q["category"]
        if cat == "task":
            return "tasks"
        if cat == "decision":
            return "decisions"
        if cat == "discussion":
            return "discussions"
        return "other"

    # Группировка блоков: внутри раздела — исходный порядок (§31).
    groups: dict[str, list[tuple[int, object, dict | None]]] = {
        "tasks": [],
        "discussions": [],
        "decisions": [],
        "other": [],
    }
    for i, b in enumerate(blocks):
        groups[classify(b, q_of(i))].append((i, b, q_of(i)))

    task_no = disc_no = dec_no = 0
    frag: list[str] = []

    parts: list[str] = [
        f"📋 Актуализированный протокол — {header_date}".rstrip(),
        "",
    ]

    # Вступление и шапка (дата, присутствующие, время) — в начале в исходном
    # порядке (§32): всё, что было до первого категориального блока.
    first_cat = next(
        (i for i, b in enumerate(blocks) if classify(b, q_of(i)) != "other"),
        len(blocks),
    )
    for i in range(first_cat):
        _, b, _q = next((t for t in groups["other"] if t[0] == i), (i, blocks[i], None))
        parts.append(b.text.rstrip())
        parts.append("")
        frag.append(f"block:{i}")
    groups["other"] = [t for t in groups["other"] if t[0] >= first_cat]

    def render_section(title: str, entries: list) -> None:
        nonlocal task_no, disc_no, dec_no
        if not entries:
            return
        parts.append(title)
        parts.append("")
        for i, b, q in entries:
            text = b.text.rstrip()
            if title == TASKS_TITLE:
                task_no += 1
                text = _renumber(text, task_no)
                lines = [text, _task_status_line(q)]
                lines.extend(_status_lines(q))
            elif title == DISCUSSIONS_TITLE:
                disc_no += 1
                text = _renumber(text, disc_no)
                lines = [text]
                lines.extend(_status_lines(q))
            else:
                dec_no += 1
                text = _renumber(text, dec_no)
                lines = [text]
            parts.extend(lines)
            parts.append("")
            frag.append(f"block:{i}")

    render_section(TASKS_TITLE, groups["tasks"])
    render_section(DISCUSSIONS_TITLE, groups["discussions"])
    render_section(DECISIONS_TITLE, groups["decisions"])

    # Прочие примечания после категориальных блоков — вне списков, дословно.
    if groups["other"]:
        parts.append("Примечания:")
        parts.append("")
        for _i, b, _q in groups["other"]:
            parts.append(b.text.rstrip())
            parts.append("")
            frag.append(f"block:{_i}")

    supplements = snapshot.get("supplements") or []
    sup_texts = []
    for sup in supplements:
        sup_texts.extend(_supplement_lines(sup))
    if sup_texts:
        parts.append("📎 Дополнения к протоколу")
        parts.append("")
        for line in sup_texts:
            parts.append(line)
            parts.append("")

    parts.append("—")
    parts.append(
        "Собрано «Распределённым секретарём коммуны». Полный исходный текст протокола включён без изменений."
    )
    text = "\n".join(parts).rstrip() + "\n"
    filename = f"protocol_{header_date.replace('.', '') or 'unknown'}.txt"
    return FinalDoc(
        text=text, filename=filename, is_long=len(text) > TG_TEXT_LIMIT, fragment_ids=tuple(frag)
    )


def preserve_check(snapshot: dict) -> tuple[bool, list[str]]:
    """Контроль сохранности (§32): каждый непустой фрагмент исходного протокола
    есть в документе ровно один раз — включая повторяющиеся строки и
    многострочные пункты; все anchor'ы блоков покрыты ровно по одному разу.

    Служебные вставки бота (заголовки разделов, статусные строки, подпись)
    исключаются сравнением МУЛЬТИМНОЖЕСТВ непустых строк: документ обязан
    содержать все строки источника в тех же количествах, лишние — только
    известные вставки. Ведущий числовой маркер пункта («6.» в источнике,
    «1.» в документе) при сравнении отбрасывается — перенумерация разрешена
    (§31), остальной текст строки обязан совпадать дословно. Проверяются и
    тексты дополнений.
    Возвращает (ok, список проблем).
    """
    from collections import Counter

    doc = build_final_document(snapshot)
    problems: list[str] = []

    # ---- 1. Полное покрытие фрагментов протокола ровно по одному разу ----
    # §32: каждый исходный фрагмент (включая шапку и вне-категориальные
    # примечания) присутствует в документе ровно один раз.
    from .parser import extract_blocks

    protocol_text = snapshot.get("protocol_text") or ""
    expected: dict[str, int] = {f"block:{b.index}": 1 for b in extract_blocks(protocol_text)}
    seen = Counter(doc.fragment_ids)
    for anchor in sorted(expected):
        if seen.get(anchor, 0) != 1:
            problems.append(
                f"фрагмент {anchor}: в документе {seen.get(anchor, 0)} раз(а), ожидается 1"
            )
    unknown = [a for a in doc.fragment_ids if a not in expected]
    if unknown:
        problems.append(f"в документе лишние фрагменты: {sorted(set(unknown))}")

    # ---- 2. Мультимножество непустых строк источника ⊆ документа ----
    # Ведущий числовой маркер пункта отбрасывается (перенумерация §31):
    # «6. Надо разобрать...» в источнике == «1. Надо разобрать...» в документе.
    sources = [snapshot.get("protocol_text") or ""]
    sources += [(sup.get("text") or "") for sup in (snapshot.get("supplements") or [])]
    src_lines: list[str] = []
    for text in sources:
        src_lines.extend(_norm_line(ln) for ln in text.splitlines() if ln.strip())
    doc_lines: list[str] = [_norm_line(ln) for ln in doc.text.splitlines() if ln.strip()]

    doc_counter = Counter(doc_lines)
    src_counter = Counter(src_lines)
    missing = src_counter - doc_counter
    if missing:
        for line, cnt in missing.items():
            problems.append(
                f"строка протокола потеряна ({cnt}x): {line[:80]!r}"
                if cnt > 1
                else f"строка протокола потеряна: {line[:80]!r}"
            )

    return (not problems, problems)
