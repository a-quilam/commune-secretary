"""Приём сообщений целевого топика и построение недельного корпуса.

Архитектура (исправлена): бот НЕ выбирает «главный протокол» и не приклеивает
к нему соседние фрагменты. Вместо этого собираются ВСЕ сообщения людей из
целевого топика за недельное окно; в один момент (вт 12:00) весь корпус в
хронологическом порядке уходит модели ОДНИМ запросом. Модель сама решает, что
важно. Никакого семантического пред-анализа и отбрасывания «непохожих» сообщений.

Модуль изолирован от сети: чистые функции над сохранёнными строками repo.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime

from .domain import SourceMessage
from .parser import starts_with_protocol_heading


def target_filter(
    chat_id: int | None,
    thread_id: int | None,
    target_chat_id: int | None,
    target_thread_id: int | None,
) -> bool:
    """True только для сообщений целевого топика. Другие топики/чаты не сохраняются."""
    if chat_id is None or target_chat_id is None:
        return False
    if chat_id != target_chat_id:
        return False
    if target_thread_id is None:
        return True
    return thread_id == target_thread_id


def score_protocol(msg: SourceMessage) -> tuple[float, list[str]]:
    """Эвристическая оценка «это похоже на протокол» (0..1) + причины.

    Диагностическая метрика: сохраняется рядом с сообщением для журнала/аудита.
    НИКОГДА не используется для фильтрации сообщений из корпуса и не влияет на
    решение об анализе — все сообщения людей хранятся и уходят в корпус.
    """
    text = msg.combined_text() or ""
    reasons: list[str] = []
    score = 0.0
    from .parser import looks_like_protocol

    base, base_reasons = looks_like_protocol(text)
    score += base * 0.7
    reasons.extend(base_reasons)
    if msg.kind == "document" and (msg.doc_name or "").lower().endswith(".txt"):
        score += 0.1
        reasons.append("txt-файл")
    if len(text) >= 400:
        score += 0.1
        reasons.append("длина>=400")
    numbered = len(re.findall(r"^\s*(?:\d+[.)]|[-–•*])\s", text, re.MULTILINE))
    if numbered >= 3:
        score += 0.1
        reasons.append(f"пунктов={numbered}")
    return min(score, 1.0), reasons


def message_text(m: dict) -> str:
    """Текстовое содержимое сохранённого сообщения (текст или прочитанный .txt)."""
    payload = m.get("payload") or {}
    return payload.get("text") or payload.get("doc_text") or ""


def is_human_message(m: dict) -> bool:
    """Сообщение человека (не бот) с непустым текстом — кандидат в корпус.

    Сообщения бота, команды и сервисные updates исключаются вызывающим (в
    app.py); здесь дополнительный защитный фильтр по флагу is_bot.
    """
    payload = m.get("payload") or {}
    if payload.get("is_bot"):
        return False
    return bool(message_text(m).strip())


# Детерминированный разделитель: сохраняет границы блоков при разбиении
# parser.extract_blocks и гарантирует, что ни один символ исходника не потерян
# и не переписан (исходный текст неприкосновенен).
PART_SEPARATOR = "\n\n"
# Служебная граница сообщения в LLM-корпусе (не является исходным текстом;
# модели запрещено цитировать эти строки).
CORPUS_BOUNDARY = "════════ MESSAGE {mid} ════════"
CORPUS_META_PREFIX = "Автор: "
_BOUNDARY_LINE_RE = re.compile(r"^════════ MESSAGE \d+ ════════\s*$")
_META_LINE_RE = re.compile(r"^Автор: .*$")


@dataclass(frozen=True)
class CorpusMessage:
    """Одна запись хронологического корпуса с метаданными источника."""

    message_id: int
    chat_id: int | None
    date: str | None
    user_id: int | None
    user_name: str | None
    edited: bool
    edit_date: str | None
    text: str


@dataclass(frozen=True)
class WeeklyCorpus:
    """Хронологический корпус недельного окна: источник + LLM-представление.

    source_text — дословная конкатенация текстов сообщений в хронологическом
        порядке (для рендерера и контроля сохранности);
    llm_text — тот же порядок, но с явными границами и метаданными сообщений
        (message_id/дата/автор), чтобы модель понимала границы источников;
    messages — метаданные всех сообщений (аудит/снимок);
    history_incomplete — диагностический флаг вызывающего (история топика
        получена не полностью). На анализ и публикацию не влияет: решения
        принимаются только по фактически сохранённым сообщениям.
    """

    source_text: str
    llm_text: str
    messages: tuple[CorpusMessage, ...]
    window_start: datetime | None = None
    window_end: datetime | None = None
    history_incomplete: bool = False

    @property
    def is_empty(self) -> bool:
        return not self.messages

    @property
    def message_ids(self) -> tuple[int, ...]:
        return tuple(m.message_id for m in self.messages)

    def to_snapshot(self) -> dict:
        """Сериализуемое представление для снимка дедлайна."""
        return {
            "source_text": self.source_text,
            "llm_text": self.llm_text,
            "message_ids": list(self.message_ids),
            "messages": [
                {
                    "message_id": m.message_id,
                    "chat_id": m.chat_id,
                    "date": m.date,
                    "user_id": m.user_id,
                    "user_name": m.user_name,
                    "edited": m.edited,
                    "edit_date": m.edit_date,
                    "text": m.text,
                }
                for m in self.messages
            ],
            "history_incomplete": self.history_incomplete,
        }


def _chrono_key(m: dict) -> tuple[str, int]:
    """Ключ хронологии: сначала дата сообщения, затем message_id.

    Дата из payload (ISO) — время отправки; message_id разрывает совпадения и
    правки (правка обновляет ту же строку и порядок не меняет).
    """
    payload = m.get("payload") or {}
    return (str(payload.get("date") or ""), int(m["message_id"]))


def strip_corpus_envelope(llm_text: str) -> str:
    """Убрать служебные границы/метаданные корпуса, вернув чистый исходный текст.

    Нужна детерминированному MockLLM (и любому офлайн-разбору): служебные строки
    границ сообщений не являются исходным текстом и не должны становиться
    цитатами. Порядок строк текста при этом не меняется.

    Строка «Автор: …» удаляется ТОЛЬКО как метаданные корпуса — сразу после
    служебной границы. Одноимённая строка ВНУТРИ сообщения человека остаётся
    частью исходного текста и не искажает разбор.
    """
    out: list[str] = []
    after_boundary = False
    for ln in (llm_text or "").splitlines():
        if _BOUNDARY_LINE_RE.match(ln):
            after_boundary = True
            continue
        if after_boundary and _META_LINE_RE.match(ln):
            after_boundary = False
            continue
        after_boundary = False
        out.append(ln)
    return "\n".join(out)


def build_corpus(
    messages: list[dict],
    *,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    history_incomplete: bool = False,
) -> WeeklyCorpus:
    """Построить недельный корпус из ВСЕХ сообщений людей, хронологически.

    Никакого отбора по сходству: в корпус попадает каждое сообщение человека с
    непустым текстом. Порядок — по времени отправки, затем по message_id
    (дубликаты update и правки уже схлопнуты repo по (chat_id, message_id)).
    """
    ordered = sorted((m for m in messages if is_human_message(m)), key=_chrono_key)
    entries: list[CorpusMessage] = []
    source_parts: list[str] = []
    llm_parts: list[str] = []
    for m in ordered:
        payload = m.get("payload") or {}
        entry = CorpusMessage(
            message_id=int(m["message_id"]),
            chat_id=m.get("chat_id"),
            date=payload.get("date"),
            user_id=payload.get("user_id"),
            user_name=payload.get("user_name"),
            edited=bool(payload.get("edit_date")),
            edit_date=payload.get("edit_date"),
            text=message_text(m),
        )
        entries.append(entry)
        source_parts.append(entry.text)
        meta_parts = [p for p in (entry.user_name, (entry.date or "")[:16].replace("T", " ")) if p]
        boundary = CORPUS_BOUNDARY.format(mid=entry.message_id)
        if meta_parts:
            llm_parts.append(f"{boundary}\n{CORPUS_META_PREFIX}{' | '.join(meta_parts)}\n{entry.text}")
        else:
            llm_parts.append(f"{boundary}\n{entry.text}")
    return WeeklyCorpus(
        source_text=PART_SEPARATOR.join(source_parts),
        llm_text="\n\n".join(llm_parts),
        messages=tuple(entries),
        window_start=window_start,
        window_end=window_end,
        history_incomplete=history_incomplete,
    )


def corpus_from_snapshot(data: dict) -> WeeklyCorpus:
    """Восстановить корпус, ЗАФИКСИРОВАННЫЙ анализом (для публикации)."""
    messages = tuple(
        CorpusMessage(
            message_id=int(m["message_id"]),
            chat_id=m.get("chat_id"),
            date=m.get("date"),
            user_id=m.get("user_id"),
            user_name=m.get("user_name"),
            edited=bool(m.get("edited")),
            edit_date=m.get("edit_date"),
            text=m.get("text") or "",
        )
        for m in (data.get("messages") or [])
    )
    return WeeklyCorpus(
        source_text=data.get("source_text") or "",
        llm_text=data.get("llm_text") or "",
        messages=messages,
        history_incomplete=bool(data.get("history_incomplete")),
    )


def append_late_messages(base: WeeklyCorpus, messages: list[dict]) -> WeeklyCorpus:
    """Дописать к зафиксированному корпусу сообщения, появившиеся ПОСЛЕ анализа.

    Инвариант публикации: текст документа обязан совпадать с текстом, по
    которому проставлены статусы вопросов (якоря ``block:<i>``). Поэтому
    проанализированная часть НЕ пересобирается (правка старого сообщения не
    меняет документ и не сдвигает нумерацию блоков), а новые сообщения
    добавляются строго в КОНЕЦ: индексы уже проанализированных блоков
    сохраняются, поздний текст публикуется в примечаниях и не теряется.
    """
    known = set(base.message_ids)
    late = [m for m in messages if int(m.get("message_id") or -1) not in known]
    if not late:
        return base
    extra = build_corpus(late)
    return WeeklyCorpus(
        source_text=_join(base.source_text, extra.source_text),
        llm_text=_join(base.llm_text, extra.llm_text),
        messages=base.messages + extra.messages,
        window_start=base.window_start,
        window_end=base.window_end,
        history_incomplete=base.history_incomplete,
    )


def _join(a: str, b: str) -> str:
    return f"{a}{PART_SEPARATOR}{b}" if a else b


def has_protocol_heading_in_window(
    messages: list[dict], window_start: datetime, window_end: datetime
) -> bool:
    """Есть ли в окне [window_start, window_end) сообщение, НАЧИНАЮЩЕЕСЯ с шапки.

    Проверка ПРИСУТСТВИЯ протокола (не выбор документа): сообщение человека,
    первая непустая строка которого — «СОБРАНИЕ дд.мм.гг(гг)» и т.п. Окно
    задаётся границами цикла (вт 22:00 — ср 06:00).
    """
    from .storage import parse_iso

    for m in messages:
        if not is_human_message(m):
            continue
        payload = m.get("payload") or {}
        ts = parse_iso(payload.get("date"))
        if ts is None:
            continue
        if not (window_start <= ts < window_end):
            continue
        if starts_with_protocol_heading(message_text(m)):
            return True
    return False
