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
            if header_key or (not marker and _COLON_TITLE_RE.match(raw)):
                heading = raw.strip()
        else:
            pending.append(raw)  # строка-продолжение

    flush()
    return blocks


# «Сильные» слова начала документа: именно они открывают новый протокол, тогда
# как «присутствовали/секретарь/дата/начало» встречаются и внутри документа.
# «Итог:» в единственном числе — типичный внутрипротокольный маркер, границей
# не считается (только множественное «Итоги»).
_DOC_START_RE = re.compile(
    r"^\s*(?:протокол\w*|собрани\w*|повестк\w*|итоги\b)", re.IGNORECASE
)
# Служебный префикс пересланного/скопированного сообщения: «[03.09.2026 04:31]
# Рома: ». Отбрасывается ОДИН раз перед проверкой начала документа. Требуется
# именно скобочная метка времени: свободный «Имя: » отбрасывать нельзя — фраза
# вида «Рома: собрание прошло спокойно» продолжила бы документ, а не открыла новый.
_DOC_PREFIX_RE = re.compile(r"^\s*\[[^\]]{1,60}\]\s*(?:\S[^:\n]{0,39}:\s*)?")


def starts_document(text: str) -> bool:
    """Начинается ли сообщение с ЗАГОЛОВКА нового документа-протокола.

    Признак границы — «сильное» слово начала документа (Протокол/Собрание/
    Повестка/Итоги) в первой непустой строке: либо с начала строки, либо после
    служебного префикса вида «[03.09.2026 04:31] Рома: ». Слабые слова
    (дата/секретарь/присутствовали/начало, «Итог:») границей НЕ считаются: они
    встречаются и внутри одного документа.

    Нужно при реконструкции многочастного протокола (ingest): части одного
    собрания склеиваются, а разные собрания — нет.
    """
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        if _DOC_START_RE.match(line):
            return True
        return bool(_DOC_START_RE.match(_DOC_PREFIX_RE.sub("", line, count=1)))
    return False


# Заголовок протокола в НАЧАЛЕ сообщения: «СОБРАНИЕ 20.04.26», «СОБРАНИЕ 02.09.2026»,
# «ПРОТОКОЛ 6 января» и т.п. Требуется и «сильное» слово, и дата — это проверка
# ПРИСУТСТВИЯ протокола в окне вторник 22:00 — среда 06:00, а не выбор документа.
_HEADING_WORD_RE = re.compile(r"^\s*(?:собрани\w*|протокол\w*)\b", re.IGNORECASE)
_HEADING_DATE_RE = re.compile(r"\d{1,2}[.\-/]\d{1,2}[.\-/]\d{2,4}")


def starts_with_protocol_heading(text: str) -> bool:
    """Начинается ли сообщение с шапки протокола («СОБРАНИЕ 20.04.26»).

    Проверка присутствия: первая непустая строка содержит «собрание/протокол»
    и дату (дд.мм.гг или дд.мм.гггг). Не является правилом выбора документа —
    используется только для решения о напоминании в окне вт 22:00 — ср 06:00.
    """
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        return bool(_HEADING_WORD_RE.match(line) and _HEADING_DATE_RE.search(line))
    return False


def locate_quote(text: str, quote: str) -> int | None:
    """Найти ДОСЛОВНУЮ цитату в оригинале и вернуть якорь "block:<i>".

    Контракт задачи A: Python не режет текст до LLM, но обязан проверить ответ
    модели — цитата должна присутствовать в оригинале дословно; якорь нужен
    рендереру для группировки и fragment_ids (§32). Якорь указывает ровно на
    тот блок, с которого начинается цитата.

    Цитата может занимать диапазон блоков: многоабзацный пункт с пустыми
    строками и буллет-продолжениями extract_blocks режет на несколько блоков
    (пустая строка/буллет открывают новый). Алгоритм (two-pointer): непустые
    строки цитаты обязаны найтись в ПОСЛЕДОВАТЕЛЬНЫХ блоках, в исходном
    порядке, каждая — дословная подстрока строки своего блока (или строка
    блока — подстрока строки цитаты: перенос); каждый блок диапазона должен
    внести ХОТЯ БЫ ОДНУ строку цитаты (иначе между кусками цитаты чужой
    текст — цитата «сшита» из разных мест и отвергается). Строки чужих
    соседей (автор пункта, хвост предыдущего) допустимы до/после строк
    цитаты внутри блока. Якорь — первый блок диапазона. Не найдено — None
    (item будет отклонён с warning'ом).
    """
    if not quote or not text:
        return None
    blocks = extract_blocks(text)
    q_lines = [ln.strip() for ln in quote.splitlines() if ln.strip()]
    if not q_lines:
        return None

    def block_lines(bi: int) -> list[str]:
        return [ln.strip() for ln in blocks[bi].text.splitlines() if ln.strip()]

    def line_hit(ln: str, bi: int) -> bool:
        return any(ln in bl or bl in ln for bl in block_lines(bi))

    def block_has_quote_line(bi: int, from_qi: int) -> bool:
        return any(line_hit(ql, bi) for ql in q_lines[from_qi:])

    for start in range(len(blocks)):
        if not block_lines(start) or not line_hit(q_lines[0], start):
            continue
        bi, qi = start, 0
        ok = True
        while qi < len(q_lines):
            if line_hit(q_lines[qi], bi):
                qi += 1
                continue
            bi += 1
            if bi >= len(blocks) or not block_has_quote_line(bi, qi):
                ok = False
                break
        if not ok:
            continue
        # каждый блок диапазона обязан внести хотя бы одну строку цитаты
        end = bi
        clean = True
        for k in range(start, end + 1):
            if not block_has_quote_line(k, 0):
                clean = False
                break
        if clean:
            return start
    return None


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
