"""Детерминированный fake-LLM.

Правила фиксированы и документированы; результат воспроизводим.
Используется в тестах и в разработке. В рабочем режиме применение mock
управляется только явно (SECRETARY_LLM_MODE=mock либо auto без ключа) и
сопровождается громким предупреждением в логе — молчаливой подмены нет.

Контракт задачи A: как настоящая модель, MockLLM получает ПОЛНЫЙ текст
протокола и сам находит границы вопросов (по тем же маркерам, по которым
раньше работал parser.extract_blocks) — схема ответа та же, что у реального
клиента: AnalysisItem.quote — дословная цитата фрагмента.
"""

from __future__ import annotations

import re

from ..parser import extract_blocks
from .base import (
    AnalysisItem,
    ClassificationResult,
    LLMClient,
    MemberRef,
    PickCategoryResult,
)

# Ключевые слова категорий. Порядок важен: сначала проверяются решающие маркеры.
TASK_PATTERNS = [
    r"нужно\s+(?:сделать|купить|починить|установить|занести|привезти|написать|заказать|подготовить|передать|повесить|оплатить|разобрать|найти)",
    r"надо\s+(?:сделать|купить|починить|установить|занести|привезти|написать|заказать|подготовить|передать|повесить|оплатить|разобрать|найти)",
    r"\b(?:сделать|купить|починить|установить|занести|привезти|заказать|подготовить|повесить|заменить|отремонтировать|согласовать|собрать)\b",
    r"\b(?:поменя[её]т|починит|купит|установит|привезёт|напишет|подготовит|закажет|принесёт|разберёт|выяснит)\b",
    r"\bсобирает\b",
    r"\bобеща(?:л|ла|ет|ют)\b",
    r"\bдоговорится\b",
    r"\bзаймётся\b",
    r"\bзадача\b",
    r"\bисполнител[ья]\b",
    r"\bотвечает\b",
    r"\bзанимается\b",
    r"\bдежурств[оа]\b",
    r"\bдедлайн\b",
    r"\bпланир(?:ует|ую)\b",
    r"\bсдела[лєю]\b",
    r"\bприн[её]с\b",
]
DECISION_PATTERNS = [
    r"нужно\s+решени[ея]",
    r"нужно\s+решить",
    r"надо\s+решить",
    r"надо\s+решать",
    r"решить[:\s]",
    r"решим",
    r"решение\s+собрания",
    r"голосу[её]м",
    r"голосовани[ея]",
    r"кто\s+за\b",
    r"выберем",
    r"предлага[ею]т?",
    r"обсудим",
    r"поставим\s+на\s+голосование",
    r"как\s+быть",
    r"что\s+делать\s+с",
]
DISCUSSION_PATTERNS = [
    r"обсужде́ни|обсудим\s+(?:что|как)",
    r"поделимся",
    r"почитаем",
    r"расскажет",
    r"пригласим",
    r"провед[её]м\s+(?:встречу|лекцию|мастер-класс)",
    r"кино|вечеринк|концерт|лекци|мастер-класс",
]

_TASK_RE = [re.compile(p, re.IGNORECASE) for p in TASK_PATTERNS]
_DEC_RE = [re.compile(p, re.IGNORECASE) for p in DECISION_PATTERNS]
_DIS_RE = [re.compile(p, re.IGNORECASE) for p in DISCUSSION_PATTERNS]

_DONE_RE = re.compile(r"сделан[оы]?|готово|выполнено|завершено|куплено|установлен", re.IGNORECASE)
_TRANS_RE = re.compile(
    r"переносим|перенесено|переносится|отложим|отложено|на\s+следующ\w*\s+собрани", re.IGNORECASE
)


def _score(text: str, patterns: list[re.Pattern[str]]) -> int:
    return sum(1 for p in patterns if p.search(text))


def classify_text(text: str) -> str:
    """Детерминированная классификация текста: 'task' | 'decision' | 'discussion'."""
    t, d = _score(text, _TASK_RE), _score(text, _DEC_RE)
    disc = _score(text, _DIS_RE)
    if t > d and t >= disc:
        return "task"
    if d > t and d >= disc:
        return "decision"
    if disc > 0 and disc >= t and disc >= d:
        return "discussion"
    # Эвристика запасного дня: вопросительный знак / длинный текст → обсуждение,
    # императив → задача.
    if "?" in text:
        return "discussion"
    if t:
        return "task"
    return "discussion"


def find_owner(text: str, members: list[MemberRef]) -> tuple[str | None, list[str]]:
    """Найти упомянутых участников. Возвращает (первый найденный, все найденные)."""
    found: list[str] = []
    low = text.lower()
    for m in members:
        for name in dict.fromkeys([m.display_name, *m.all_names]):
            if not name:
                continue
            # граница слова, регистр не важен
            if re.search(rf"(?<!\w){re.escape(name.lower())}(?!\w)", low):
                found.append(name)
                break
    return (found[0] if found else None), found


class MockLLM(LLMClient):
    """Воспроизводимый тестовый анализ с фиксированными правилами."""

    mode = "mock"
    model_name = "mock-rules-v1"

    async def analyze_protocol(self, text: str, members: list[MemberRef]) -> ClassificationResult:
        # «Семантика» мока: те же детерминированные маркеры границ, что были у
        # parser.extract_blocks, — но применяет их САМ мок, внутри модели.
        # Python-стороне уходит только результат со ссылками-цитатами.
        # Корпус приходит с служебными границами/метаданными сообщений: мок их
        # снимает, чтобы цитаты оставались дословными фрагментами исходника.
        from ..ingest import strip_corpus_envelope

        items: list[AnalysisItem] = []
        for b in extract_blocks(strip_corpus_envelope(text)):
            head = b.text.strip()
            # блоки-заголовки/шапка протокола не являются вопросами
            if len(head) < 12 or _HEADER_RE.match(head):
                continue
            items.append(self._item(head, members))
        return ClassificationResult(items=items, model=self.model_name)

    def _item(self, text: str, members: list[MemberRef]) -> AnalysisItem:
        cat = classify_text(text)
        owner, candidates = find_owner(text, members)
        conf = {
            ("task", True): 0.8,
            ("task", False): 0.6,
            ("decision", False): 0.65,
            ("discussion", False): 0.6,
        }.get((cat, bool(owner)), 0.6)
        notes = None
        if cat == "task":
            if _DONE_RE.search(text) and "не" not in text[:20].lower():
                notes = "похоже, задача уже выполнена"
            if _TRANS_RE.search(text):
                notes = "вопрос перенесён на будущее"
            if len(candidates) > 1:
                notes = "несколько упомянутых участников, исполнитель неоднозначен"
        return AnalysisItem(
            quote=text,
            category=cat,  # type: ignore[arg-type]
            owner=owner,
            owner_candidates=candidates,
            confidence=conf,
            notes=notes,
        )

    async def pick_category(self, text: str, members: list[MemberRef]) -> PickCategoryResult:
        cat = classify_text(text)
        if cat == "task":
            # «не задача» исключает категорию task: оставляем решение/обсуждение
            cat = "decision" if _score(text, _DEC_RE) > 0 else "discussion"
        owner, _ = find_owner(text, members)
        return PickCategoryResult(category=cat, owner=owner, confidence=0.55, notes=None)  # type: ignore[arg-type]


_HEADER_RE = re.compile(
    r"^(?:протокол|итоги|собрание|присутствовали|отсутствовали|секретарь|дата|начало|окончание|повестка)"
    r"[\s:：]|^[=\-–—*\s]{3,}$|^\d{1,2}[./]\d{1,2}(\.\d{2,4})?$",
    re.IGNORECASE,
)
