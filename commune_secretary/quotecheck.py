"""Детерминированная проверка цитат LLM-ответа (задача A4).

Три уровня (без семантики, без обращения к модели):
  1. verified   — цитата найдена в исходнике ДОСЛОВНО (точное совпадение);
  2. recovered  — найдена после нормализации ТОЛЬКО типографики и пробелов
                  (кавычки/тире/многоточие/неразрывные пробелы/переносы строк);
  3. unverified — не найдена: похожая/дописанная/выдуманная цитата НЕ
                  принимается и модель повторно не вызывается.

Модуль изолирован: чистые функции над строками, ни сети, ни Telegram, ни
обращения к LLM. Возвращается статус И диапазон символов В ИСХОДНОМ тексте:
нормализация строит карту индексов, поэтому диапазон всегда указывает на
реальные позиции исходника (никакой подмены текста).

Границы нормализации намеренно узкие: регистр НЕ меняется (смена регистра —
смысловое различие), слова не заменяются, опечатки не исправляются,
фрагменты не склеиваются и не сокращаются. Принимается только различие,
которое не меняет ни одного значимого символа.
"""

from __future__ import annotations

from dataclasses import dataclass

from .llm.base import QuoteStatus

# 1:1 типографические замены (символ -> канонический ASCII-эквивалент).
_TYPO_MAP: dict[str, str] = {
    "\u2018": "'",  # ‘
    "\u2019": "'",  # ’
    "\u201a": "'",  # ‚
    "\u201b": "'",  # ‛
    "\u2032": "'",  # ′
    "\u201c": '"',  # “
    "\u201d": '"',  # ”
    "\u201e": '"',  # „
    "\u201f": '"',  # ‟
    "\u2033": '"',  # ″
    "\u00ab": '"',  # «
    "\u00bb": '"',  # »
    "\u2039": "'",  # ‹
    "\u203a": "'",  # ›
    "\u2012": "-",  # –
    "\u2013": "-",  # –
    "\u2014": "-",  # —
    "\u2015": "-",  # ―
    "\u2212": "-",  # −
    "\u2043": "-",  # ⁃
    "\u00a0": " ",  # NBSP
    "\u2009": " ",  # тонкий
    "\u202f": " ",  # узкий неразрывный
    "\u2007": " ",  # цифровой пробел
    "\u2002": " ",  # en space
    "\u2003": " ",  # em space
    "\u3000": " ",  # ideographic space
    "\u2026": ".",  # … (нормализуем в точку; многоточие = три точки не склеиваем)
    "\uFEFF": "",  # BOM: удаляется (не символ текста)
}
# Последовательности, которые нормализуются как единица.
_MULTI_MAP: tuple[tuple[str, str], ...] = (
    ("\r\n", "\n"),
    ("\r", "\n"),
    ("...", "."),  # «...» и «…» дают одинаковый результат
    ("\u2026", "."),
)


@dataclass(frozen=True)
class QuoteHit:
    """Результат проверки: статус, диапазон в исходнике, источник."""

    status: QuoteStatus
    start: int | None = None
    end: int | None = None  # exclusive
    matched: str | None = None
    message_id: str | None = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        """Цитата подтверждена (verified/recovered) — годится для вопроса."""
        return self.status in (QuoteStatus.VERIFIED, QuoteStatus.RECOVERED)


def _normalize_with_map(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Нормализовать текст и построить карту «норм-символ -> диапазон исходника».

    Возвращаемый список spans имеет ту же длину, что нормализованная строка:
    spans[i] — (start, end) в ИСХОДНОМ тексте для i-го нормализованного символа.
    Так диапазон совпадения однозначно проецируется обратно в исходник.
    """
    out: list[str] = []
    spans: list[tuple[int, int]] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        matched_multi = False
        for pat, rep in _MULTI_MAP:
            if text.startswith(pat, i):
                # многоточие/CRLF: заменяем всю последовательность одним символом
                out.append(rep)
                spans.append((i, i + len(pat)))
                i += len(pat)
                matched_multi = True
                break
        if matched_multi:
            continue
        if ch.isspace():
            # run пробельных символов -> один пробел; диапазон — весь run
            j = i
            while j < n and text[j].isspace():
                j += 1
            out.append(" ")
            spans.append((i, j))
            i = j
            continue
        rep = _TYPO_MAP.get(ch)
        if rep is None:
            out.append(ch)
            spans.append((i, i + 1))
            i += 1
        elif rep == "":
            i += 1  # символ удаляется (BOM) — норм-символа нет
        else:
            out.append(rep)
            spans.append((i, i + 1))
            i += 1
    return "".join(out), spans


@dataclass(frozen=True)
class _Segment:
    message_id: str | None
    text: str
    start: int  # смещение текста сегмента в склеенном исходнике
    norm_text: str
    norm_spans: list[tuple[int, int]]


class CorpusIndex:
    """Индекс корпуса для проверки цитат (сегменты = сообщения источника)."""

    def __init__(self, segments: list[tuple[str | None, str]], separator: str = "\n\n"):
        self.separator = separator
        built: list[_Segment] = []
        offset = 0
        for idx, (mid, text) in enumerate(segments):
            if idx:
                offset += len(separator)
            norm_text, norm_spans = _normalize_with_map(text)
            built.append(
                _Segment(
                    message_id=mid,
                    text=text,
                    start=offset,
                    norm_text=norm_text,
                    norm_spans=norm_spans,
                )
            )
            offset += len(text)
        self._segments = built

    @property
    def source_text(self) -> str:
        """Полный склеенный исходник (совпадает с корпусом для проверки)."""
        return self.separator.join(s.text for s in self._segments)

    def locate_all(self, quote: str, message_id: str | None = None) -> list[QuoteHit]:
        """ВСЕ подтверждённые вхождения цитаты (а не только первое).

        Одинаковая формулировка может встречаться в источнике несколько раз
        (в одном сообщении или в разных). Возврат ВСЕХ кандидатов позволяет
        вызывающему обнаружить неоднозначность, а не принять первое вхождение
        (`.find()`) за истинное. Пустой список — цитата не подтверждена.

        Порядок: сначала все точные совпадения; если их нет — все
        нормализованные (типографика/пробелы). Возвращаемые диапазоны всегда
        указывают на реальные позиции ИСХОДНОГО текста.
        """
        if not quote or not quote.strip():
            return []
        targets = self._targets(message_id)
        if not targets:
            return []
        hits: list[QuoteHit] = []
        # 1. точные совпадения (все вхождения во всех подходящих сегментах)
        for seg in targets:
            start = 0
            while True:
                idx = seg.text.find(quote, start)
                if idx < 0:
                    break
                hits.append(
                    QuoteHit(
                        QuoteStatus.VERIFIED,
                        start=seg.start + idx,
                        end=seg.start + idx + len(quote),
                        matched=quote,
                        message_id=seg.message_id,
                    )
                )
                start = idx + max(1, len(quote))
        if hits:
            return hits
        # 2. нормализованные совпадения (типографика/пробелы)
        nq, _ = _normalize_with_map(quote)
        if nq.strip():
            for seg in targets:
                start = 0
                while True:
                    idx = seg.norm_text.find(nq, start)
                    if idx < 0:
                        break
                    src_start = seg.norm_spans[idx][0]
                    src_end = seg.norm_spans[idx + len(nq) - 1][1]
                    hits.append(
                        QuoteHit(
                            QuoteStatus.RECOVERED,
                            start=seg.start + src_start,
                            end=seg.start + src_end,
                            matched=seg.text[src_start:src_end],
                            message_id=seg.message_id,
                        )
                    )
                    start = idx + max(1, len(nq))
        return hits

    def locate(self, quote: str, message_id: str | None = None) -> QuoteHit:
        """Проверить цитату; при message_id — искать ТОЛЬКО в этом сообщении.

        Возвращает ПЕРВОЕ подтверждённое вхождение либо unverified с причиной.
        Вызывающему, которому важна неоднозначность, нужен `locate_all`.
        """
        if not quote or not quote.strip():
            return QuoteHit(QuoteStatus.UNVERIFIED, reason="пустая цитата")
        targets = self._targets(message_id)
        if not targets:
            return QuoteHit(
                QuoteStatus.UNVERIFIED,
                reason=f"сообщение {message_id!r} не найдено в корпусе",
                message_id=message_id,
            )
        hits = self.locate_all(quote, message_id)
        if hits:
            return hits[0]
        return QuoteHit(
            QuoteStatus.UNVERIFIED,
            reason="цитата не найдена дословно в протоколе (ни точным, ни типографическим совпадением)",
            message_id=message_id,
        )

    def _targets(self, message_id: str | None) -> list[_Segment]:
        if message_id is None:
            return list(self._segments)
        mid = str(message_id)
        return [s for s in self._segments if s.message_id is not None and s.message_id == mid]


def corpus_index(corpus) -> CorpusIndex:
    """Построить индекс из WeeklyCorpus (ingest.WeeklyCorpus)."""
    return CorpusIndex([(str(m.message_id), m.text) for m in corpus.messages])


def index_from_text(source_text: str) -> CorpusIndex:
    """Индекс из одного текста (без разбиения по сообщениям)."""
    return CorpusIndex([(None, source_text or "")])
