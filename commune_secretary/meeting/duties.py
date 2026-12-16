"""Дежурные пункты шапки (ТЗ §14.2): сохранение исходного вида без интерпретации.

Дежурные пункты — Markdown-чеклисты, таблицы, абзацы и заголовки после шапки.
Алгоритм сохраняет исходный порядок, текст, отметки чекбоксов и таблицы;
не сокращает содержание; не превращает незакрытый чекбокс в «невыполненное
решение»; не извлекает задачи для опросов (ТЗ §14.2).
"""

from __future__ import annotations

import re

from .models import DutyBlock

CHECKBOX_RE = re.compile(r"^\s*[-*]\s+\[( |x|X)?\]\s*(.*)$")
TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
LIST_RE = re.compile(r"^\s*[-*]\s+(.*)$")
SEP_RE = re.compile(r"^\s*(:?-{3,}|\*{3,}|_{3,})\s*$")


def parse_duty_blocks(remaining_markdown: str) -> list[DutyBlock]:
    """Разобрать оставшийся после шапки текст в блоки дежурных пунктов.

    Разметка Markdown сохраняется в text; вид блока — kind. Отметка чекбокса
    — checked (None = не чеклист). Каждый элемент чеклиста — отдельный блок
    со своей отметкой. Контентные строки не отбрасываются.
    """
    blocks: list[DutyBlock] = []
    text = remaining_markdown or ""
    lines = text.split("\n")
    i = 0
    n = len(lines)

    def push(kind: str, chunk: list[str], checked: bool | None = None) -> None:
        content = "\n".join(chunk).strip("\n")
        if content.strip():
            blocks.append(DutyBlock(kind=kind, text=content, checked=checked))

    while i < n:
        line = lines[i]

        m = CHECKBOX_RE.match(line)
        if m:
            # каждый чекбокс — отдельный блок со своей отметкой (ТЗ §14.2:
            # фактическая отметка каждого пункта сохраняется)
            checked = None if m.group(1) is None else m.group(1).lower() == "x"
            push("checklist", [line], checked)
            i += 1
            continue

        if TABLE_ROW_RE.match(line):
            chunk = [line]
            i += 1
            while i < n and (TABLE_ROW_RE.match(lines[i]) or SEP_RE.match(lines[i])):
                chunk.append(lines[i])
                i += 1
            push("table", chunk)
            continue

        hm = HEADING_RE.match(line)
        if hm:
            push("heading", [line])
            i += 1
            continue

        if SEP_RE.match(line):
            i += 1
            continue

        if line.strip() == "":
            i += 1
            continue

        lm = LIST_RE.match(line)
        if lm:
            chunk = [line]
            i += 1
            while i < n and LIST_RE.match(lines[i]) and not CHECKBOX_RE.match(lines[i]):
                chunk.append(lines[i])
                i += 1
            push("list", chunk)
            continue

        # абзац: до пустой строки/структурного элемента
        chunk = [line]
        i += 1
        while (
            i < n
            and lines[i].strip()
            and not (
                CHECKBOX_RE.match(lines[i])
                or TABLE_ROW_RE.match(lines[i])
                or HEADING_RE.match(lines[i])
                or LIST_RE.match(lines[i])
                or SEP_RE.match(lines[i])
            )
        ):
            chunk.append(lines[i])
            i += 1
        push("paragraph", chunk)

    return blocks
