"""Итоговый документ: исходный текст сохраняется, статусы добавляются маркерами.

Рендерер детерминированный (без LLM): опирается на снимок дедлайна и позиции
вопросов в исходном тексте («block:<i>»). Исходный текст не перефразируется.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

TG_TEXT_LIMIT = 4096


@dataclass(frozen=True)
class FinalDoc:
    text: str
    filename: str
    is_long: bool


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


def _status_lines(q: dict) -> list[str]:
    cat = q["category"]
    status = q["status"]
    who = _name_of(q)
    comment = (q.get("comment") or "").strip()
    lines: list[str] = []
    if q.get("not_task") or cat in ("decision", "discussion"):
        label = (
            "🗳️ Требует решения собрания"
            if (cat == "decision" or status == "needs_decision")
            else "💬 Обсуждение"
        )
        lines.append(label)
        if comment:
            lines.append(f"Комментарий: {comment}")
        return lines
    if status == "done":
        head = "✅ Сделано"
    elif status == "in_progress":
        head = "🔄 В работе"
    elif status == "unchanged":
        head = "💤 Без изменений"
    elif status == "blocked":
        head = "🧱 Застопорилось"
    elif status == "needs_decision":
        head = "🗳️ Нужно решение собрания"
    else:
        head = "⚪ Нет ответа"
    if who:
        lines.append(f"{head}. Ответственный: {who}")
    else:
        lines.append(f"{head}. Ответственный не найден")
    if comment:
        lines.append(f"Комментарий: {comment}")
    return lines


def build_final_document(snapshot: dict) -> FinalDoc:
    """Собрать документ из снимка: исходные блоки + маркеры статусов."""
    protocol_text: str = snapshot.get("protocol_text") or ""
    from .parser import extract_blocks

    blocks = extract_blocks(protocol_text) if protocol_text else []
    by_anchor = {q["source_anchor"]: q for q in snapshot.get("questions", [])}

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

    parts: list[str] = [
        f"📋 Актуализированный протокол — {header_date}".rstrip(),
        "Статусы собраны у участников до 21:30. Исходный текст протокола сохранён без изменений.",
        "",
    ]
    for i, block in enumerate(blocks):
        anchor = f"block:{i}"
        q = by_anchor.get(anchor)
        parts.append(block.text.rstrip())
        if q is not None:
            for line in _status_lines(q):
                parts.append(line)
        parts.append("")
    supplements = snapshot.get("supplements") or []
    if supplements:
        parts.append("📎 Дополнения к протоколу")
        parts.append("")
        for sup in supplements:
            sup_text = (sup.get("text") or "").strip()
            if sup_text:
                parts.append(sup_text.rstrip())
                parts.append("")
    parts.append("—")
    parts.append(
        "Собрано «Распределённым секретарём коммуны». Полный исходный текст протокола включён без изменений."
    )
    text = "\n".join(parts).rstrip() + "\n"
    filename = f"protocol_{header_date.replace('.', '') or 'unknown'}.txt"
    return FinalDoc(text=text, filename=filename, is_long=len(text) > TG_TEXT_LIMIT)


def preserve_check(snapshot: dict) -> tuple[bool, list[str]]:
    """Проверка сохранности: каждая непустая строка исходного протокола есть в документе.

    Проверяются и тексты дополнений. Возвращает (ok, список пропавших строк).
    """
    doc = build_final_document(snapshot)
    doc_lines = {ln.strip() for ln in doc.text.splitlines() if ln.strip()}
    missing = []
    sources = [snapshot.get("protocol_text") or ""]
    sources += [(sup.get("text") or "") for sup in (snapshot.get("supplements") or [])]
    for text in sources:
        for ln in text.splitlines():
            s = ln.strip()
            if s and s not in doc_lines:
                missing.append(ln)
    return (not missing, missing)
