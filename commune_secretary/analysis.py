"""Задача A: детерминированная обработка ответа модели (не семантика).

Модуль — единственный источник правил «что считать принятым item» и «какое
состояние у прогона анализа». Используется ОБОИМА сторонами (LLM-клиент и
планировщик), поэтому критерии клиента и планировщика не могут разойтись.

Правила (ТЗ A4/A6):
- цитата проверяется детерминированно (quotecheck) — точное совпадение,
  нормализация типографики либо unverified;
- ДУБЛИКАТ цитаты (тот же вопрос дважды) отбрасывается: остаётся первый;
- unverified items НЕ назначаются, НЕ опрашиваются и НЕ публикуются как факты:
  они попадают в отдельный реестр (их возвращает verify_items) и в диагностику;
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


@dataclass
class VerificationOutcome:
    verified: list[VerifiedItem] = field(default_factory=list)
    unverified: list[UnverifiedItem] = field(default_factory=list)
    # Дубликаты: (индекс item, индекс первого item с той же подтверждённой цитатой)
    duplicates: list[tuple[int, int]] = field(default_factory=list)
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


def verify_items(result: ClassificationResult, index: CorpusIndex) -> VerificationOutcome:
    """Проверить все items ответа; дедуп по цитате; аннотировать статусы.

    Возвращает outcome; items в result НЕ мутируются (копии). Ни одна ошибка
    цитаты не «прощается» молча: причина каждой попадает в warnings/реестр.
    """
    out = VerificationOutcome(warnings=list(result.warnings))
    seen: dict[str, int] = {}
    for idx, it in enumerate(result.items, start=1):
        hit = index.locate(it.quote or "", it.source_message_id)
        if hit.status is QuoteStatus.UNVERIFIED:
            reason = hit.reason or "цитата не подтверждена"
            out.unverified.append(
                UnverifiedItem(item=it, reason=reason, message_id=it.source_message_id, index=idx)
            )
            out.warnings.append(f"item #{idx}: {reason}")
            continue
        if hit.matched and hit.matched in seen:
            # Дубликат: два item с одной подтверждённой цитатой — один вопрос.
            dup_of = seen[hit.matched]
            out.duplicates.append((idx, dup_of))
            out.warnings.append(
                f"item #{idx}: дублирующая цитата (уже item #{dup_of}) — пропущена"
            )
            continue
        seen[hit.matched or ""] = idx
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
