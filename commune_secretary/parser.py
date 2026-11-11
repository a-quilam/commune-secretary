"""Детерминированное разбиение протокола на блоки.

Модуль без зависимостей от LLM/Telegram: только регулярки и работа со строками.
Исходный текст неприкосновенен: маркеры пунктов и строки-продолжения сохраняются
дословно; пустые строки служат разделителями (при реконструкции игнорируются).
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class Block:
    """Фрагмент исходного протокола.

    index  — порядковый номер блока (якорь в документе: "block:<index>");
    text   — ДОСЛОВНЫЙ многострочный фрагмент, маркер пункта остаётся внутри;
    heading— заголовок/шапка, если блок ими является (вопросами не считаются).
    """

    index: int
    text: str
    heading: str | None = None


# Маркер пункта: «1.» «1)» — цифра с точкой/скобкой, после которой конец строки
# или пробел (чтобы не цеплять даты вида «6.01»).
_NUM_MARK_RE = re.compile(r"^\s*\d{1,3}[.)](?:\s|$)")
# Буллеты: «—» «–» «•» «*» (и ASCII "-"), за которыми пробел.
_BULLET_MARK_RE = re.compile(r"^\s*(?:[—–•]\s+|[-*]\s+)")
# Заголовок-секция вида «== X ==».
_SECTION_RE = re.compile(r"^\s*={2,}\s*(.+?)\s*={2,}\s*$")
# Ключевые слова шапки протокола в начале строки.
_HEADER_KEY_RE = re.compile(
    r"^\s*(?:протокол|итоги|собрание|повестка|присутствов\w*|отсутствов\w*|"
    r"секретарь|дата|начало|окончание)\b",
    re.IGNORECASE,
)
# Короткая строка, целиком заканчивающаяся двоеточием — подпись секции
# («Прочее/болтовня:»).
_COLON_TITLE_RE = re.compile(r"^\s*[^:!?]{2,60}:\s*$")


def _is_marker(line: str) -> bool:
    return bool(_NUM_MARK_RE.match(line) or _BULLET_MARK_RE.match(line))


def extract_blocks(text: str) -> list[Block]:
    """Разбить протокол на блоки.

    Новый блок открывают: нумерованный/буллет-маркер, ключевое слово шапки
    («Протокол», «Присутствовали:», «Секретарь:», …), заголовок «== X ==» или
    любая непустая строка после пустой (продолжения без маркера прилипают к
    текущему блоку). Пустой/мусорный текст -> [].
    """
    if not text or not text.strip():
        return []

    blocks: list[Block] = []
    pending: list[str] = []
    heading: str | None = None

    def flush() -> None:
        nonlocal pending, heading
        if pending:
            blocks.append(Block(index=len(blocks), text="\n".join(pending), heading=heading))
            pending = []
            heading = None

    for raw in text.splitlines():
        if not raw.strip():
            flush()  # пустая строка закрывает текущий блок и сама не хранится
            continue

        m = _SECTION_RE.match(raw)
        if m:  # секционный заголовок — всегда отдельный однострочный блок
            flush()
            pending, heading = [raw], m.group(1)
            flush()
            continue

        header_key = _HEADER_KEY_RE.match(raw)
        marker = _is_marker(raw)
        if header_key or marker or not pending:
            flush()
            pending = [raw]
            if header_key:
                heading = raw.strip()
            elif not marker and _COLON_TITLE_RE.match(raw):
                heading = raw.strip()
        else:
            pending.append(raw)  # строка-продолжение

    flush()
    return blocks


def _norm_lines(s: str) -> list[str]:
    return [ln.strip() for ln in s.splitlines() if ln.strip()]


def reconstruct(blocks: list[Block], original: str) -> bool:
    """Инвариант разбора: конкатенация блоков покрывает весь оригинал.

    Пустые строки — разделители и не хранятся, поэтому сравниваются
    нормализованные последовательности непустых строк (без пропусков и дублей).
    """
    return _norm_lines(original) == [ln for b in blocks for ln in _norm_lines(b.text)]


_PROTO_WORDS_RE = re.compile(
    r"\b(?:протокол\w*|итог\w*|собрани\w*|присутствов\w*)\b", re.IGNORECASE
)
_HEADER_HINT_RE = re.compile(r"\b(?:секретарь|присутствов\w*)\b", re.IGNORECASE)


def looks_like_protocol(text: str) -> tuple[float, list[str]]:
    """Эвристическая «протокольность» текста: (оценка 0..1, причины).

    Слова «протокол/итоги/собрание/присутствовали» +0.4, маркированных пунктов
    ≥3 +0.3, длина ≥400 +0.2, есть шапка (секретарь/присутствовали) +0.1.
    Используется ingest'ом для выбора актуального протокола и напоминания.
    """
    t = text or ""
    reasons: list[str] = []
    score = 0.0
    if _PROTO_WORDS_RE.search(t):
        score += 0.4
        reasons.append("есть слова протокола (протокол/итоги/собрание/присутствовали)")
    n_items = sum(1 for ln in t.splitlines() if _is_marker(ln))
    if n_items >= 3:
        score += 0.3
        reasons.append(f"маркированных пунктов: {n_items}")
    if len(t.strip()) >= 400:
        score += 0.2
        reasons.append("объём ≥ 400 символов")
    if _HEADER_HINT_RE.search(t):
        score += 0.1
        reasons.append("есть шапка (секретарь/присутствовали)")
    return min(round(score, 2), 1.0), reasons
