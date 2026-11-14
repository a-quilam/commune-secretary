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


def _text_of(m: dict) -> str:
    """Текстовое содержимое сохранённого сообщения (текст или прочитанный .txt)."""
    payload = m.get("payload") or {}
    return payload.get("text") or payload.get("doc_text") or ""


def is_protocol_like(m: dict) -> bool:
    """Сообщение может быть частью протокола: не бот, score >= 0.5, непустой текст."""
    return (
        not (m.get("payload") or {}).get("is_bot")
        and m.get("candidate_score", 0) >= 0.5
        and bool(_text_of(m).strip())
    )


# Детерминированный разделитель частей одного протокола: пустая строка добавляет
# только границу блока (parser.extract_blocks), ни один символ частей не теряется
# и не переписывается (§32: исходный текст неприкосновенен).
PART_SEPARATOR = "\n\n"


def group_protocol_documents(messages: list[dict]) -> list[list[dict]]:
    """Сгруппировать протоколоподобные сообщения в документы (части одного протокола).

    Telegram режет длинный текст на сообщения ≤4096 символов, поэтому один
    протокол часто приходит двумя-тремя частями. Части склеиваются ТОЛЬКО при
    совпадении явных границ и метаданных:

    - один и тот же чат и топик (thread_id);
    - один и тот же отправитель (user_id);
    - сообщение не открывает НОВУЮ шапку документа (parser.starts_document):
      сильное слово начала документа («Протокол/Собрание/Повестка/Итоги») в
      первой непустой строке — граница между разными собраниями, а не
      продолжение предыдущего.

    Внутри документа части идут строго по возрастанию message_id (хронология
    без учёта правок: правка обновляет ту же строку, порядок частей не меняет).
    Сообщения с score < 0.5 частями не считаются — случайная реплика в топик
    протокол не «удлиняет».
    """
    from .parser import starts_document

    buckets: dict[tuple, list[dict]] = {}
    for m in sorted(messages, key=lambda x: x["message_id"]):
        if not is_protocol_like(m):
            continue
        key = (
            m["chat_id"],
            m.get("thread_id"),
            (m.get("payload") or {}).get("user_id"),
        )
        buckets.setdefault(key, []).append(m)

    docs: list[list[dict]] = []
    # порядок документов детерминирован: по первому (наименьшему) message_id
    for bucket in sorted(buckets.values(), key=lambda b: b[0]["message_id"]):
        parts: list[dict] = []
        for m in bucket:
            if parts and starts_document(_text_of(m)):
                docs.append(parts)
                parts = []
            parts.append(m)
        if parts:
            docs.append(parts)
    return docs


def _doc_key(doc: list[dict]) -> tuple:
    """Приоритет документа: полноценность (score) -> свежая правка -> поздний id."""
    return max(
        (m["candidate_score"], m.get("edit_date") or "", m["message_id"]) for m in doc
    )


def select_protocol(messages: list[dict], fixed_message_id: int | None = None) -> dict | None:
    """Выбрать актуальный протокол из сохранённых сообщений сессии.

    Возвращает «кандидат» — словарь основного (последнего) сообщения документа
    плюс:
      * ``combined_text`` — ПОЛНЫЙ текст документа: все части одного протокола,
        склеенные хронологически через детерминированный разделитель
        (PART_SEPARATOR). Именно этот текст уходит в LLM одним вызовом и в снимок;
      * ``part_ids`` — message_id всех частей в порядке склейки (аудит: из чего
        собран текст).

    Если анализ уже выполнен и зафиксирован protocol_message_id, документ
    берётся тот, что содержит это сообщение, а текст обрезается до частей
    с message_id <= зафиксированного: вопросы созданы именно из этого текста,
    а поздние сообщения остаются дополнениями и не «дописываются» задним числом.
    Без фиксации приоритет документа: полноценность (score) -> свежая правка
    (edit_date) -> поздний message_id. Собственные сообщения бота исключены.
    """
    docs = group_protocol_documents(messages)
    if not docs:
        return None

    doc: list[dict] | None = None
    main: dict | None = None
    if fixed_message_id is not None:
        for d in docs:
            hit = next((m for m in d if m["message_id"] == fixed_message_id), None)
            if hit is not None:
                doc, main = d, hit
                break
    if doc is None:
        doc = max(docs, key=_doc_key)
        main = max(doc, key=lambda m: m["message_id"])

    parts = [m for m in doc if m["message_id"] <= main["message_id"]]
    parts.sort(key=lambda m: m["message_id"])
    combined = PART_SEPARATOR.join(_text_of(m) for m in parts)
    return {
        **main,
        "combined_text": combined,
        "part_ids": tuple(m["message_id"] for m in parts),
        "part_count": len(parts),
    }


def candidate_text(candidate: dict | None) -> str:
    """Полный текст документа-кандидата (все части протокола, по порядку)."""
    if not candidate:
        return ""
    if "combined_text" in candidate:
        return candidate["combined_text"]
    return _text_of(candidate)


SUPPLEMENT_MARK = re.compile(r"(?i)\b(дополн|добав)")


def select_supplements(messages: list[dict], main: dict | None) -> list[dict]:
    """Дополнения к основному протоколу (публикуются вместе с ним).

    Дополнение — сообщение ПОСЛЕ последней части основного документа
    (message_id больше), не от бота, с непустым текстом, у которого score >= 0.5
    (протокольный фрагмент, не ставший основным) ИЛИ в тексте есть маркер
    «дополн…/добав…». Части самого документа (``part_ids`` кандидата) в
    дополнения не попадают: их текст уже включён в основной. Возвращается
    по возрастанию message_id. Дополнения НЕ анализируются повторно: вопросы
    создаются только из основного протокола (вопросы по дополнениям появились
    бы после дедлайна — их статусы собрать негде).
    """
    if main is None:
        return []
    # части документа идентифицируются парой (message_id, chat_id): message_id
    # уникален только в пределах чата
    part_ids = set(main.get("part_ids") or ()) | {main["message_id"]}
    own = {(m["message_id"], m["chat_id"]) for m in messages if m["message_id"] in part_ids}
    if not own:
        own = {(main["message_id"], main["chat_id"])}
    main_mid = max(mid for mid, _ in own)
    out: list[dict] = []
    for m in sorted(messages, key=lambda x: x["message_id"]):
        if (m["message_id"], m["chat_id"]) in own:
            continue  # это часть основного документа
        if m["message_id"] <= main_mid:
            continue  # дополнения ищем только после основного
        if m["payload"].get("is_bot"):
            continue
        text = _text_of(m).strip()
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
