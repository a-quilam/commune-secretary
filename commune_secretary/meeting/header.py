"""Детерминированный разбор шапки собрания (ТЗ §14).

Markdown/HTML шапки разбирается правилами, без LLM. Содержание сохраняется:
имена дословно (включая «(?)» и противоречия), пустые поля отличаются от
отсутствующих, неизвестные блоки не отбрасываются.
"""

from __future__ import annotations

import html as html_mod
import re
from datetime import datetime, time

from .models import MeetingHeader

# Известные поля шапки (ТЗ §14): названия закреплены за РанДомом, матчим
# по подписи поля (до двоеточия), регистронезависимо, «ё»/«е» эквивалентны.
FIELD_PATTERNS = [
    ("host", "Ведущий собрания"),
    ("host", "Ведущий"),
    ("present", "Присутствуют"),
    ("present", "Присутствовали"),
    ("late", "Опоздавшие"),
    ("absent", "Отсутствуют"),
    ("absent", "Отсутствовали"),
    ("start", "Начало собрания"),
    ("end", "Конец собрания"),
]

DATE_RE = re.compile(r"(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{4})")

# Точное название страницы собрания (ТЗ Q1 §D): «Собрание D.M.YYYY»,
# ведущие нули и внешние пробелы допустимы; «Шаблон» и похожие — нет.
PAGE_DATE_RE = re.compile(r"\s*Собрание\s+(\d{1,2})\.(\d{1,2})\.(\d{4})\s*", re.IGNORECASE)

# Локальное время шапки (ТЗ Q1 §D): «21:52», «22.00», «1:27»; разделитель
# может быть точкой (как пишут люди), секунды не записываются.
CLOCK_RE = re.compile(r"\s*(\d{1,2})[:.](\d{2})\s*")


def page_date(title: str | None) -> str | None:
    """Дата страницы «Собрание D.M.YYYY» -> «YYYY-MM-DD» (ТЗ Q1 §D).

    Точное совпадение (fullmatch, re.I); внешние пробелы и ведущие нули
    допустимы. «Шаблон», «Собрание» без даты и невозможные даты (31.02)
    возвращают None.
    """
    if not title:
        return None
    m = PAGE_DATE_RE.fullmatch(title)
    if not m:
        return None
    day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        datetime(year, month, day)
    except ValueError:
        return None
    return f"{year}-{month:02d}-{day:02d}"


def parse_clock(text: str | None) -> time | None:
    """Локальное время шапки -> time (ТЗ Q1 §D).

    «22.00», «1:27» -> time; пустая строка, None и мусор -> None.
    """
    if not text:
        return None
    m = CLOCK_RE.fullmatch(text)
    if not m:
        return None
    try:
        return time(int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None


# метка с двоеточием, обрамлённая в Markdown целиком: «**Ведущий собрания:**»
_MD_LABEL_COLON_RE = re.compile(r"^\s*(?:\*\*|__)\s*([^:*_]+?)\s*:\s*(?:\*\*|__)\s*(.*)$")


def _norm_label(s: str) -> str:
    return s.strip().lower().replace("ё", "е")


def _split_names(value: str) -> list[str]:
    """Разделение списка имён.

    Разделители — запятая; имена не разбиваются по пробелам (ТЗ §25.4
    принцип для задач; в шапке списки коммунаров традиционно через запятую).
    Дословные имена: внешние пробелы снимаются, содержимое не меняется.
    """
    parts = value.split(",")
    return [p.strip() for p in parts if p.strip()]


def _strip_inline_html(text: str) -> str:
    """Безопасное декодирование HTML-вставок (ТЗ §14, §22.4).

    Убираем теги, декодируем сущности; текстовое содержание сохраняется
    дословно. Исполнение содержимого исключено by construction (regex+replace).
    """
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return html_mod.unescape(text)


def parse_header(markdown: str) -> tuple[MeetingHeader, str]:
    """Разобрать шапку из начала документа.

    Возвращает (header, remaining_markdown) — оставшийся текст после шапки
    (дежурные пункты и прочее). Шапкой считается начальный блок до первой
    пустой строки, следующей за известными полями; строки, не совпавшие с
    известными полями, сохраняются в unknown_blocks.
    """
    header = MeetingHeader()
    text = _strip_inline_html(markdown or "")
    lines = text.split("\n")

    known_labels = {_norm_label(alias) for _, alias in FIELD_PATTERNS}
    field_map = {_norm_label(alias): name for name, alias in FIELD_PATTERNS}

    consumed = 0
    header_ended = False
    unknown: list[dict] = []

    for i, raw_line in enumerate(lines):
        line = raw_line.strip()
        consumed = i + 1
        if not line:
            # пустая строка: шапка продолжается, пока не встречена содержательная
            # часть после уже собранных полей (заголовок дежурных пунктов и т.п.)
            rest = [x.strip() for x in lines[i + 1 :] if x.strip()]
            if rest and _norm_label(rest[0].split(":")[0]) not in known_labels:
                header_ended = True
                break
            continue

        # заголовки дежурных пунктов заканчивают шапку (эта строка остаётся
        # в remaining, поэтому consumed указывает на неё, а не за неё)
        if re.match(r"^#{1,6}\s", raw_line) or re.match(r"^[-*]\s*\[", line):
            consumed = i
            header_ended = True
            break

        if ":" in line:
            # Markdown-обрамлённая метка с двоеточием («**Ведущий собрания:**»):
            # двоеточие стоит внутри обрамления, поэтому обычный partition
            # разрезал бы метку. Обрамление снимается только с метки; значение
            # остаётся дословным (ТЗ §14)
            md = _MD_LABEL_COLON_RE.match(line)
            if md:
                label, value = md.group(1), md.group(2).strip()
            else:
                label, _, value = line.partition(":")
            name = field_map.get(_norm_label(label))
            if name:
                value = value.strip()
                if name == "host":
                    header.host = value or None
                elif name == "present":
                    header.present_field_present = True
                    header.present = _split_names(value)
                elif name == "late":
                    header.late_field_present = True
                    header.late = _split_names(value)
                elif name == "absent":
                    header.absent_field_present = True
                    header.absent = _split_names(value)
                elif name == "start":
                    ok = parse_clock(value) is not None
                    header.start_time = value if ok else None
                    if value:
                        header.start_time_raw = value
                    if value and not ok:
                        header.conflicts.append(
                            f"MEETING_HEADER_CONFLICT: unparseable start time {value!r}"
                        )
                elif name == "end":
                    ok = parse_clock(value) is not None
                    header.end_time = value if ok else None
                    if value:
                        header.end_time_raw = value
                    if value and not ok:
                        header.conflicts.append(
                            f"MEETING_HEADER_CONFLICT: unparseable end time {value!r}"
                        )
                continue
        # дата из заголовка страницы «Собрание 15.12.2026»
        m = DATE_RE.search(line)
        if m and header.meeting_date is None and "собрание" in _norm_label(line):
            header.meeting_date = f"{m.group(3)}-{m.group(2).zfill(2)}-{m.group(1).zfill(2)}"
            header.title = line
            continue
        unknown.append({"line": line})

    # противоречие: ведущий среди отсутствующих (ТЗ §14.1 — сохраняем, диагностируем)
    if header.host:
        host_norm = _norm_label(header.host)
        if any(_norm_label(a) == host_norm for a in header.absent):
            header.conflicts.append("MEETING_HEADER_CONFLICT: host listed as absent")

    header.unknown_blocks = unknown

    remaining = "" if not header_ended else "\n".join(lines[consumed:])
    return header, remaining


def parse_meeting_date_from_title(title: str | None) -> str | None:
    """Извлечение даты из названия страницы «Собрание 15.12.2026» (ТЗ §13)."""
    if not title:
        return None
    m = DATE_RE.search(title)
    if not m:
        return None
    return f"{m.group(3)}-{m.group(2).zfill(2)}-{m.group(1).zfill(2)}"
