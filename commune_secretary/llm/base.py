"""LLM-слой: схемы данных и интерфейс. Модуль изолирован от UI, Telegram и планировщика.

Контракт анализа (задача A): модель получает ПОЛНЫЙ исходный текст протокола
ОДНИМ вызовом и сама определяет границы вопросов. Python не режет текст на
блоки до модели и не делает пред-анализ: только валидация ответа (схема,
обязательные поля, дословность цитат), матчинг имён и якоря для рендера.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from pydantic import BaseModel, Field

from ..domain import Category, Member


class MemberRef(BaseModel):
    """Сведения об участнике, доступные модели (минимум персональных данных)."""

    display_name: str
    all_names: list[str] = Field(default_factory=list)


class AnalysisItem(BaseModel):
    """Один вопрос, найденный моделью в ПОЛНОМ тексте протокола.

    quote — ДОСЛОВНАЯ цитата фрагмента исходного текста: модель не вправе
    перефразировать, склеивать куски из разных мест или выдумывать текст.
    Планировщик проверяет, что цитата присутствует в оригинале дословно,
    восстанавливает якорь block:<i> и создаёт вопрос с source_text = quote.
    """

    quote: str = Field(description="дословный фрагмент исходного протокола")
    category: Category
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
    notes: str | None = Field(
        default=None, description="примечания модели, отделённые от исходного текста"
    )


class ClassificationResult(BaseModel):
    """Структурированный результат разбора протокола. Проходит валидацию схемы."""

    items: list[AnalysisItem]
    model: str = "mock"
    warnings: list[str] = Field(default_factory=list)


class PickCategoryResult(BaseModel):
    """Ответ на «это не задача»: категория и пояснение."""

    category: Category  # decision | discussion
    owner: str | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    notes: str | None = None


class LLMError(Exception):
    """Ошибка вызова/валидации LLM. Не должна приводить к потере исходного текста."""


class LLMClient(ABC):
    """Интерфейс модели. Реализации: MockLLM (детерминированный) и OpenAICompatLLM.

    analyze_protocol — ЕДИНСТВЕННЫЙ путь анализа: один вызов, на входе полный
    текст протокола + список участников с вариантами имён. Никаких блоков,
    деревьев секций и многошагового семантического разбора на Python.
    """

    mode: str = "abstract"  # 'mock' | 'real'
    model_name: str = ""

    @abstractmethod
    async def analyze_protocol(
        self, text: str, members: list[MemberRef]
    ) -> ClassificationResult:
        """Проанализировать ПОЛНЫЙ текст протокола одним вызовом."""

    @abstractmethod
    async def pick_category(self, text: str, members: list[MemberRef]) -> PickCategoryResult:
        """Определить категорию для вопроса, помеченного «это не задача»."""


def members_to_refs(members: list[Member]) -> list[MemberRef]:
    return [MemberRef(display_name=m.display_name, all_names=m.all_names()) for m in members]
