"""LLM-слой: схемы данных и интерфейс. Модуль изолирован от UI, Telegram и планировщика."""

from __future__ import annotations

from abc import ABC, abstractmethod

from pydantic import BaseModel, Field

from ..domain import Category, Member


class Block(BaseModel):
    """Блок исходного протокола, полученный детерминированным разбором (parser.py)."""

    index: int = Field(ge=0, description="позиция блока в исходном документе")
    text: str = Field(description="ДОСЛОВНЫЙ текст блока — LLM не вправе перефразировать")
    heading: str | None = Field(default=None, description="заголовок блока, если найден")


class MemberRef(BaseModel):
    """Сведения об участнике, доступные модели (минимум персональных данных)."""

    display_name: str
    all_names: list[str] = Field(default_factory=list)


class AnalysisItem(BaseModel):
    """Результат анализа одного блока."""

    block: int = Field(ge=0)
    category: Category
    owner: str | None = Field(
        default=None, description="предполагаемый исполнитель: имя из списка участников"
    )
    owner_candidates: list[str] = Field(default_factory=list)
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
    """Интерфейс модели. Реализации: MockLLM (детерминированный) и OpenAICompatLLM."""

    mode: str = "abstract"  # 'mock' | 'real'
    model_name: str = ""

    @abstractmethod
    async def classify_blocks(
        self, blocks: list[Block], members: list[MemberRef]
    ) -> ClassificationResult:
        """Классифицировать каждый блок протокола."""

    @abstractmethod
    async def pick_category(self, text: str, members: list[MemberRef]) -> PickCategoryResult:
        """Определить категорию для вопроса, помеченного «это не задача»."""


def members_to_refs(members: list[Member]) -> list[MemberRef]:
    return [MemberRef(display_name=m.display_name, all_names=m.all_names()) for m in members]
