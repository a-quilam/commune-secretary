"""Задача A: детерминированная обработка ответа модели (не семантика).

Модуль — ЕДИНСТВЕННЫЙ источник правил «что считать принятым item» и «какое
состояние у прогона анализа». Проверка цитат выполняется здесь (планировщик),
а не в LLM-клиенте: только у планировщика есть точный корпус с ID сообщений.
LLM-клиент отвечает лишь за HTTP, сырой ответ и JSON/Pydantic-схему.

Правила (ТЗ A4/A6):
- цитата проверяется детерминированно (quotecheck) — точное совпадение,
  нормализация типографики либо unverified;
- СОВПАДЕНИЕ ТЕКСТА ЦИТАТЫ НЕ ЯВЛЯЕТСЯ ОСНОВАНИЕМ ДЛЯ УДАЛЕНИЯ вопроса:
  одинаковые формулировки в разных сообщениях — разные вопросы; несколько
  самостоятельных пунктов из одного абзаца — разные вопросы;
- НЕОДНОЗНАЧНОЕ сопоставление (цитата найдена в нескольких местах источника
  либо несколько пунктов ссылаются на ОДИН И ТОТ ЖЕ фрагмент) — НЕ «первое
  совпадение»: такой пункт не становится вопросом автоматически, а уходит в
  реестр неподтверждённых на административную проверку;
- unverified/неоднозначные items НЕ назначаются, НЕ опрашиваются и НЕ
  публикуются как факты: они попадают в отдельный реестр (их возвращает
  verify_items) и в диагностику;
- состояние прогона: complete (все items подтверждены), partial (часть
  подтверждена, часть — нет), failed (не подтверждён НИ ОДИН item).

Состояние reported_state модели НЕ влияет на статус вопроса: статус берётся
только из ответов участников (ТЗ D3).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from .llm.base import AnalysisItem, ClassificationResult, LLMError, QuoteStatus
from .quotecheck import CorpusIndex

RUN_COMPLETE = "complete"
RUN_PARTIAL = "partial"
RUN_FAILED = "failed"


@dataclass
class VerifiedItem:
    """Item с подтверждённой цитатой: позиция в исходнике + сам item."""

    item: AnalysisItem
    status: QuoteStatus
    start: int
    end: int
    matched: str
    message_id: str | None
    index: int = 0  # порядковый номер в ответе модели (для диагностики)
    anchor: int = 0  # block:<anchor> в исходнике (заполняет планировщик)


@dataclass
class UnverifiedItem:
    """Item, чья цитата не подтверждена. НЕ становится вопросом."""

    item: AnalysisItem
    reason: str
    message_id: str | None = None
    index: int = 0  # порядковый номер в ответе модели (для диагностики)
    # Неоднозначное сопоставление (цитата найдена в нескольких местах источника):
    # такой пункт требует административной проверки, а не автоматического выбора.
    ambiguous: bool = False


@dataclass
class VerificationOutcome:
    verified: list[VerifiedItem] = field(default_factory=list)
    unverified: list[UnverifiedItem] = field(default_factory=list)
    # Дубликаты: (индекс item, индекс первого item с той же подтверждённой цитатой)
    duplicates: list[tuple[int, int]] = field(default_factory=list)
    # Неоднозначные items (подмножество unverified) — для административной проверки.
    ambiguous: list[UnverifiedItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.verified) + len(self.unverified) + len(self.duplicates)

    @property
    def state(self) -> str:
        """complete | partial | failed по подтверждённым items (ТЗ A6).

        - complete: все items подтверждены ЛИБО модель честно не нашла ни одного
          пункта (валидный пустой ответ — не отказ разбора);
        - partial: часть подтверждена, часть изолирована как неподтверждённая;
        - failed: пункты были, но НИ ОДИН не подтверждён (весь ответ недостоверен).
        """
        if self.verified and not self.unverified:
            return RUN_COMPLETE
        if self.verified and self.unverified:
            return RUN_PARTIAL
        if not self.unverified:
            return RUN_COMPLETE  # валидный пустой ответ: вопросов просто нет
        return RUN_FAILED

    def unverified_summary(self, limit: int = 5) -> str:
        """Короткая сводка причин для уведомления суперадмина/диагностики."""
        if not self.unverified:
            return ""
        parts = []
        for u in self.unverified[:limit]:
            snippet = (u.item.quote or "").strip().replace("\n", " ")[:40]
            parts.append(f"#{u.index}: {u.reason} ({snippet!r})")
        if len(self.unverified) > limit:
            parts.append(f"…и ещё {len(self.unverified) - limit}")
        return "; ".join(parts)


def _item_signature(it: AnalysisItem) -> tuple[str, str, str]:
    """Детерминированная «содержательная подпись» item (без fuzzy-матчинга).

    Служит лишь для распознавания ПОЛНОГО повтора одного и того же пункта
    (модель дважды вернула ровно тот же вопрос). Различие в категории,
    ответственном или формулировке означает самостоятельный пункт, который
    НЕ удаляется из-за совпадения цитаты.
    """
    owner = " ".join((it.owner or "").lower().split())
    title = " ".join((it.title or "").lower().split())
    cat = getattr(it.category, "value", it.category)
    return (str(cat), owner, title)


def verify_items(result: ClassificationResult, index: CorpusIndex) -> VerificationOutcome:
    """Проверить все items ответа; аннотировать статусы (ТЗ A4/A6).

    Ключевое правило (v0.1.1): СОВПАДЕНИЕ ТЕКСТА ЦИТАТЫ НЕ ЯВЛЯЕТСЯ ОСНОВАНИЕМ
    ДЛЯ УДАЛЕНИЯ вопроса. Поэтому:
    - одинаковые цитаты из РАЗНЫХ сообщений — разные вопросы (идентичность
      включает id сообщения и проверенный диапазон источника);
    - два содержательно разных действия из одного абзаца (разные категория/
      ответственный/формулировка) — разные вопросы, даже при общей цитате;
    - отбрасывается только ПОЛНЫЙ повтор одного и того же пункта (совпали
      диапазон И содержательная подпись) — как дубль ответа модели.

    Неоднозначность ПОИСКА (цитата найдена в источнике несколько раз) НЕ
    разрешается выбором первого вхождения (`.find()`): такой пункт не
    становится вопросом автоматически, а уходит в реестр неподтверждённых с
    пометкой `ambiguous` — на административную проверку.

    Возвращает outcome; items в result НЕ мутируются (копии). Ни одна ошибка
    цитаты не «прощается» молча: причина каждой попадает в warnings/реестр.
    """
    out = VerificationOutcome(warnings=list(result.warnings))
    seen: dict[str, tuple[int, tuple[str, str, str]]] = {}
    for idx, it in enumerate(result.items, start=1):
        quote = it.quote or ""
        if not quote.strip():
            reason = "пустая цитата"
            out.unverified.append(
                UnverifiedItem(
                    item=it, reason=reason, message_id=it.source_message_id, index=idx
                )
            )
            out.warnings.append(f"item #{idx}: {reason}")
            continue
        hits = index.locate_all(quote, it.source_message_id)
        if not hits:
            # причина отказа — из обычной проверки (сообщение не найдено / нет совпадений)
            miss = index.locate(quote, it.source_message_id)
            reason = miss.reason or "цитата не подтверждена"
            out.unverified.append(
                UnverifiedItem(
                    item=it, reason=reason, message_id=it.source_message_id, index=idx
                )
            )
            out.warnings.append(f"item #{idx}: {reason}")
            continue
        if len(hits) > 1:
            # Цитата встречается в источнике НЕСКОЛЬКО раз: выбор первого
            # вхождения был бы произвольным. Не угадываем — на проверку.
            reason = (
                "цитата найдена в нескольких местах источника "
                f"({len(hits)} совпадений) — нужна административная проверка"
            )
            u = UnverifiedItem(
                item=it,
                reason=reason,
                message_id=it.source_message_id,
                index=idx,
                ambiguous=True,
            )
            out.unverified.append(u)
            out.ambiguous.append(u)
            out.warnings.append(f"item #{idx}: {reason}")
            continue
        hit = hits[0]
        annotated = it.model_copy(
            update={
                "quote_status": hit.status,
                "quote_start": hit.start,
                "quote_end": hit.end,
                # source_text вопроса — ДОСЛОВНЫЙ фрагмент исходника, а не
                # (возможно) слегка отличающаяся по типографике цитата модели.
                "quote": hit.matched or it.quote,
            }
        )
        # Идентичность = (id сообщения + проверенный диапазон). Совпадение
        # ТЕКСТА без совпадения диапазона — НЕ дубль.
        key = f"{hit.message_id}:{hit.start}:{hit.end}"
        sig = _item_signature(it)
        if key in seen:
            first_idx, first_sig = seen[key]
            if first_sig == sig:
                # Полный повтор одного пункта — отбрасываем (дубль ответа модели).
                out.duplicates.append((idx, first_idx))
                out.warnings.append(
                    f"item #{idx}: полный повтор item #{first_idx} — пропущен"
                )
                continue
            # Разные пункты с общим фрагментом источника: НЕ удаляем ни один.
            out.warnings.append(
                f"item #{idx}: делит фрагмент источника с item #{first_idx} — "
                "самостоятельный пункт сохранён"
            )
            out.verified.append(
                VerifiedItem(
                    item=annotated,
                    status=hit.status,
                    start=hit.start or 0,
                    end=hit.end or 0,
                    matched=hit.matched or it.quote,
                    message_id=hit.message_id,
                    index=idx,
                )
            )
            continue
        seen[key] = (idx, sig)
        out.verified.append(
            VerifiedItem(
                item=annotated,
                status=hit.status,
                start=hit.start or 0,
                end=hit.end or 0,
                matched=hit.matched or it.quote,
                message_id=hit.message_id,
                index=idx,
            )
        )
    return out


def canonical_corpus_hash(corpus) -> str:
    """Стабильный хеш канонического корпуса (ТЗ C4).

    Хешируются ТОЛЬКО значимые поля (id сообщения, автор, дата отправки, текст)
    в хронологическом порядке; служебная разметка корпуса в хеш не входит, а
    порядок задаётся сортировкой по (дата, message_id), чтобы повторная сборка
    того же корпуса давала тот же хеш. Правка текста/новое сообщение хеш меняют.
    """
    h = hashlib.sha256()
    for m in sorted(
        corpus.messages, key=lambda x: (str(x.date or ""), int(x.message_id))
    ):
        h.update(str(m.message_id).encode())
        h.update(b"\x1f")
        h.update(str(m.user_id).encode())
        h.update(b"\x1f")
        h.update(str(m.date or "").encode())
        h.update(b"\x1f")
        h.update((m.text or "").encode("utf-8"))
        h.update(b"\x1e")
    return h.hexdigest()


def parse_raw_response(raw: str, schema: type) -> ClassificationResult:
    """Разобрать СОХРАНЁННЫЙ сырой ответ модели БЕЗ сети (ТЗ A5/C4.6).

    Единственная точка локального переразбора: тот же словарь/валидация, что и
    у сетевого клиента (openai_compat), поэтому повторный разбор сохранённого
    ответа не может дать иной результат. Ошибки -> LLMError (не падение), как
    при обычном разборе; сетевых запросов здесь нет по построению.
    """
    from .llm.openai_compat import strip_fences

    try:
        payload = json.loads(strip_fences(raw or ""))
    except (ValueError, TypeError) as e:
        raise LLMError(f"LLM: сохранённый ответ не разбирается как JSON: {e!r}") from e
    if payload == {} or (isinstance(payload, dict) and not payload):
        raise LLMError(f"LLM: сохранённый ответ — пустой JSON вместо схемы ({schema.__name__})")
    try:
        result: ClassificationResult = schema.model_validate(payload)
    except ValueError as e:
        raise LLMError(f"LLM: сохранённый ответ не проходит схему ({schema.__name__}): {e!r}") from e
    return result.model_copy(update={"raw_response": raw})
