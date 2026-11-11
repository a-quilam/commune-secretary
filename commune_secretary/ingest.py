"""Приём и отбор протоколов: фильтрация updates, оценка «протокольности», выбор актуального.

Логика уровня приложения; транспортно-зависимый разбор — в tg/normalize.py.
"""

from __future__ import annotations

import re

from .domain import SourceMessage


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


_BIG = re.compile(r"\S")


def score_protocol(msg: SourceMessage) -> tuple[float, list[str]]:
    """Эвристическая оценка «это похоже на протокол собрания» (0..1) + причины.

    Используется для: выбора актуального протокола из нескольких и решения
    о напоминании (случайное короткое сообщение напоминание не подавляет).
    """
    text = msg.combined_text() or ""
    reasons: list[str] = []
    score = 0.0
    # импорт на месте, чтобы не тянуть модуль парсера на старте приложения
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
    if msg.thread_id is not None:
        score += 0.0  # топик проверяется фильтром, на оценку не влияет
    return min(score, 1.0), reasons


def is_protocol_candidate(msg: SourceMessage) -> bool:
    """Достаточно ли сообщения, чтобы считать его протоколом (и подавить напоминание)."""
    score, _ = score_protocol(msg)
    return score >= 0.5 and not msg.is_bot and bool((msg.combined_text() or "").strip())


def select_protocol(messages: list[dict], fixed_message_id: int | None = None) -> dict | None:
    """Выбрать актуальный протокол из сохранённых сообщений сессии.

    Если анализ уже выполнен и зафиксирован protocol_message_id, возвращается
    именно он: вопросы созданы из этого текста, смена «основного» после
    анализа рассинхронизировала бы документ и статусы. Прочие сообщения
    (поздние копии, правки) остаются в списке и могут попасть в дополнения.
    Без фиксации приоритет: полноценность (score) -> свежая правка (edit_date)
    -> поздний message_id. Собственные сообщения бота исключены при сохранении.
    """
    candidates = [
        m
        for m in messages
        if not m["payload"].get("is_bot")
        and m["candidate_score"] >= 0.5
        and ((m["payload"].get("text") or m["payload"].get("doc_text") or "").strip())
    ]
    if not candidates:
        return None
    if fixed_message_id is not None:
        for m in candidates:
            if m["message_id"] == fixed_message_id:
                return m

    def key(m: dict):
        edit = m.get("edit_date") or ""
        return (m["candidate_score"], edit, m["message_id"])

    return max(candidates, key=key)


SUPPLEMENT_MARK = re.compile(r"(?i)\b(дополн|добав)")


def select_supplements(messages: list[dict], main: dict | None) -> list[dict]:
    """Дополнения к основному протоколу (публикуются вместе с ним).

    Дополнение — сообщение ПОСЛЕ основного (message_id больше), не от бота,
    с непустым текстом, у которого score >= 0.5 (протокольный фрагмент, не
    ставший основным) ИЛИ в тексте есть маркер «дополн…/добав…». Возвращается
    по возрастанию message_id. Дополнения НЕ анализируются повторно: вопросы
    создаются только из основного протокола (вопросы по дополнениям появились
    бы после дедлайна — их статусы собрать негде).
    """
    if main is None:
        return []
    out: list[dict] = []
    for m in sorted(messages, key=lambda x: x["message_id"]):
        if m["message_id"] == main["message_id"] and m["chat_id"] == main["chat_id"]:
            continue  # это и есть основной протокол
        if m["message_id"] < main["message_id"]:
            continue  # дополнения ищем только после основного
        if m["payload"].get("is_bot"):
            continue
        text = (m["payload"].get("text") or m["payload"].get("doc_text") or "").strip()
        if not text:
            continue
        marked = bool(SUPPLEMENT_MARK.search(text))
        if m["candidate_score"] >= 0.5 or marked:
            out.append(
                {
                    "message_id": m["message_id"],
                    "chat_id": m["chat_id"],
                    "text": text,
                    "score": m["candidate_score"],
                    "marked": marked,
                }
            )
    return out
