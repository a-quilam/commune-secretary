"""LLM-слой: схемы данных и интерфейс. Модуль изолирован от UI, Telegram и планировщика.

Контракт анализа (задача A): модель получает ПОЛНЫЙ исходный текст протокола
ОДНИМ вызовом и сама определяет границы вопросов. Python не режет текст на
блоки до модели и не делает пред-анализ: только валидация ответа (схема,
обязательные поля, дословность цитат), матчинг имён и якоря для рендера.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from enum import StrEnum

from pydantic import BaseModel, Field

from ..domain import Category, Member


class ReportedState(StrEnum):
    """Состояние дела ПО ТЕКСТУ ИСХОДНИКА (гипотеза модели, не ответ участника).

    Никогда не используется как «факт» для итогового протокола: статус берётся
    только из ответов участников (см. ТЗ D3). Служит подсказкой/аудитом.
    """

    NEW = "new"
    IN_PROGRESS = "in_progress"
    REPORTED_DONE = "reported_done"
    DEFERRED = "deferred"
    UNKNOWN = "unknown"


class DecisionState(StrEnum):
    """Состояние решения собрания по тексту (adopted/rejected/deferred/open)."""

    OPEN = "open"
    ADOPTED = "adopted"
    REJECTED = "rejected"
    DEFERRED = "deferred"


class QuoteStatus(StrEnum):
    """Результат ДЕТЕРМИНИРОВАННОЙ проверки цитаты (ТЗ A4).

    verified   — цитата найдена в исходнике дословно;
    recovered  — найдена после нормализации ТОЛЬКО типографики (обратное
                 отображение однозначно: длина строки сохраняется);
    unverified — не найдена: item не назначается, не опрашивается и
                 публикуется только в отдельном реестре (ТЗ A6).
    """

    VERIFIED = "verified"
    RECOVERED = "recovered"
    UNVERIFIED = "unverified"


class MemberRef(BaseModel):
    """Сведения об участнике, доступные модели (минимум персональных данных)."""

    display_name: str
    all_names: list[str] = Field(default_factory=list)


class AnalysisItem(BaseModel):
    """Один вопрос, найденный моделью в ПОЛНОМ тексте протокола.

    quote — ДОСЛОВНАЯ цитата фрагмента исходного текста: модель не вправе
    перефразировать, склеивать куски из разных мест или выдумывать текст.
    Планировщик проверяет цитату детерминированно (ТЗ A4): точное совпадение,
    совпадение после нормализации типографики либо unverified — и только
    verified/recovered items становятся вопросами.

    Поля quote_status/quote_start/quote_end НЕ являются частью контракта
    модели: их проставляет детерминированный верификатор уже после разбора
    ответа (в JSON-схему они не попадают).
    """

    quote: str = Field(description="дословный фрагмент исходного протокола")
    category: Category
    source_message_id: str | None = Field(
        default=None,
        description="id сообщения корпуса, из которого взята цитата (если модель его указала)",
    )
    title: str | None = Field(
        default=None,
        description="короткая формулировка вопроса; НЕ участвует в идентичности при повторном анализе",
    )
    owner: str | None = Field(
        default=None,
        description=(
            "ответственный: коммунар, которому секретарь адресует вопрос о состоянии дела; "
            "имя из списка участников либо имя из текста, если он не зарегистрирован; "
            "null — ответственного по тексту определить нельзя"
        ),
    )
    owner_candidates: list[str] = Field(
        default_factory=list,
        description=(
            "имена, которые модель рассматривала как возможных ответственных, "
            "но отклонила; НЕ кандидаты на автоматическое назначение"
        ),
    )
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    reported_state: ReportedState | None = Field(
        default=None, description="состояние дела по тексту исходника (гипотеза модели)"
    )
    decision_state: DecisionState | None = Field(
        default=None, description="состояние решения собрания по тексту"
    )
    due_date: str | None = Field(default=None, description="срок из текста или null")
    notes: str | None = Field(
        default=None, description="примечания модели, отделённые от исходного текста"
    )
    # Заполняется детерминированной верификацией (ТЗ A4) — НЕ из ответа модели.
    quote_status: QuoteStatus = Field(default=QuoteStatus.UNVERIFIED, exclude=True)
    quote_start: int | None = Field(default=None, exclude=True)
    quote_end: int | None = Field(default=None, exclude=True)


class ClassificationResult(BaseModel):
    """Структурированный результат разбора протокола. Проходит валидацию схемы."""

    items: list[AnalysisItem]
    model: str = "mock"
    warnings: list[str] = Field(default_factory=list)
    # Сырой ответ модели (если клиент его сохранил). Хранится вне event_log.
    raw_response: str | None = Field(default=None, exclude=True)
    # Items, чья цитата НЕ подтверждена (не попали в items). Заполняет
    # детерминированный верификатор; планировщик строит из них отдельный реестр
    # (ТЗ A6) и не назначает/не опрашивает их.
    unverified_items: list[AnalysisItem] = Field(default_factory=list, exclude=True)
    # Число отброшенных дублей цитат (диагностика; сами дубли не хранятся).
    duplicate_count: int = Field(default=0, exclude=True)
    # Идентификатор сообщения корпуса по каждому item — для якорной идентичности.
    usage_json: str | None = Field(default=None, exclude=True)


class LLMError(Exception):
    """Ошибка вызова/валидации LLM. Не должна приводить к потере исходного текста."""

    # Сырой ответ модели, если он был получен ДО сбоя (валидация/разбор). Нужен
    # планировщику, чтобы сохранить ответ для локального разбора без сети (ТЗ A5).
    raw_response: str | None = None


class LLMClient(ABC):
    """Интерфейс модели. Реализации: MockLLM (детерминированный) и OpenAICompatLLM.

    analyze_protocol — ЕДИНСТВЕННЫЙ путь обращения к модели: один вызов по
    расписанию (вт 12:00), на входе полный текст протокола + список участников
    с вариантами имён. Никаких блоков, деревьев секций и многошагового
    семантического разбора на Python. Кнопочные сценарии (в т.ч. «это не
    задача») категорию у модели НЕ запрашивают: её выбирает участник.
    """

    mode: str = "abstract"  # 'mock' | 'real'
    model_name: str = ""

    @abstractmethod
    async def analyze_protocol(
        self, text: str, members: list[MemberRef]
    ) -> ClassificationResult:
        """Проанализировать ПОЛНЫЙ текст протокола одним вызовом."""


def members_to_refs(members: list[Member]) -> list[MemberRef]:
    return [MemberRef(display_name=m.display_name, all_names=m.all_names()) for m in members]
