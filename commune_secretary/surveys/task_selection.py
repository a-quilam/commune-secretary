"""Отбор задач для опросов (ТЗ Q5 §A, §9.2).

Нормативный классификатор: ровно одно решение на карточку по фактам
(TaskSelectionFacts), без эвристик и без чтения переписок. «Кто поднял
вопрос?» и автор карточки — никогда не источник назначения (ТЗ §25.3).
Legacy TaskSelector сохранён как тонкая обёртка над select_task.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from commune_secretary.yougile.config import (
    COL_FREE_TASKS,
    COL_IN_WORK,
    COL_WAITING,
    YouGileConfig,
)
from commune_secretary.yougile.models import Task

STICKER_ASSIGNEE = "067b1910-403f-481f-84a5-2bcc1438ca4d"  # «Ответственный»
STICKER_PRIORITY = "40856c96-3262-4eb5-9c52-541c10be7c57"  # «Приоритет»
STICKER_STATUS = "e4602ef0-0728-4e72-a9f3-f4f3af31811d"  # «Статус»

ACTIVE_COLUMNS = (COL_IN_WORK, COL_WAITING)


class Selection(StrEnum):
    """Решение отбора (ТЗ Q5 §A): selected | excluded | uncertain."""

    SELECTED = "selected"
    EXCLUDED = "excluded"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class TaskSelectionFacts:
    """Факты отбора (ТЗ Q5 §A). None = сведения неполные, не догадка."""

    correct_board: bool | None = None
    column_id: str | None = None
    complete: bool | None = None
    archived: bool | None = None
    has_explicit_assignment: bool | None = None
    terminal_status_conflict: bool = False


def facts_from_task(t: Task, cfg: YouGileConfig) -> TaskSelectionFacts:
    """Факты из карточки (ТЗ Q5 §A).

    has_explicit_assignment: True — непустой текст стикера «Ответственный»
    ИЛИ >=1 нативный assignedUserIds; False — оба источника получены и пусты;
    None — неполные сведения (ошибка чтения стикера != отсутствие
    ответственного). Источник получен, когда карточка пришла из источника
    (raw не None): карта стикеров у полученной карточки полна, отсутствие
    ключа = получен-пусто (ТЗ Q5 §A, стр. 36); у неполученной карточки
    (raw None, синтетические тестовые объекты) сведения неполны.
    """
    col_uuids = {c.uuid for c in cfg.columns}
    correct_board = None if t.column_id is None else t.column_id in col_uuids

    sticker_raw = t.stickers.get(STICKER_ASSIGNEE)
    obtained = t.raw is not None  # карточка получена из источника
    sticker_obtained = obtained or sticker_raw is not None
    native_obtained = obtained or bool(t.assignee_user_ids)
    native_nonempty = bool(t.assignee_user_ids)
    sticker_nonempty = bool((sticker_raw or "").strip())
    if sticker_nonempty or native_nonempty:
        has_explicit: bool | None = True
    elif sticker_obtained and native_obtained:
        has_explicit = False
    else:
        has_explicit = None

    # Статус «Готово» при complete=False — конфликт терминального статуса
    # (ТЗ Q5 §A); «Ждет»/«В работе» совместимы с открытым поручением.
    status_raw = t.stickers.get(STICKER_STATUS)
    conflict = bool(
        status_raw is not None
        and status_raw.strip().casefold() == "готово"
        and t.completed is False
    )
    return TaskSelectionFacts(
        correct_board=correct_board,
        column_id=t.column_id,
        complete=t.completed,
        archived=t.archived,
        has_explicit_assignment=has_explicit,
        terminal_status_conflict=conflict,
    )


def select_task(f: TaskSelectionFacts, cfg: YouGileConfig) -> tuple[Selection, str]:
    """Нормативное решение отбора (ТЗ Q5 §A, §9.2). Порядок проверок фиксирован."""
    if f.correct_board is False:
        return Selection.EXCLUDED, "OTHER_BOARD"
    if f.complete is True or bool(f.archived):
        return Selection.EXCLUDED, "COMPLETED_OR_ARCHIVED"
    if (
        f.correct_board is None
        or f.complete is None
        or f.archived is None
        or f.column_id is None
    ):
        return Selection.UNCERTAIN, "SELECTION_FACTS_UNKNOWN"
    if f.column_id in ACTIVE_COLUMNS:
        if f.terminal_status_conflict:
            return Selection.UNCERTAIN, "TERMINAL_STATUS_CONFLICT"
        return Selection.SELECTED, "ACTIVE_COLUMN"
    if f.column_id == COL_FREE_TASKS:
        if f.has_explicit_assignment is True and not f.terminal_status_conflict:
            return Selection.SELECTED, "FREE_WITH_ASSIGNMENT"
        if f.has_explicit_assignment is None or f.terminal_status_conflict:
            return Selection.UNCERTAIN, "FREE_ASSIGNMENT_OR_STATUS_UNKNOWN"
        return Selection.EXCLUDED, "FREE_WITHOUT_ASSIGNMENT"
    known_excluded = {c.uuid for c in cfg.columns} - set(ACTIVE_COLUMNS) - {COL_FREE_TASKS}
    if f.column_id in known_excluded:
        if f.has_explicit_assignment is True:
            return Selection.EXCLUDED, "ASSIGNED_IN_EXCLUDED_COLUMN"
        return Selection.EXCLUDED, "EXCLUDED_COLUMN"
    return Selection.UNCERTAIN, "UNKNOWN_COLUMN"


@dataclass
class SelectionResult:
    """Результат отбора: включённые и исключённые с причинами (ТЗ §27)."""

    selected: list[Task] = field(default_factory=list)
    excluded: list[dict] = field(default_factory=list)
    diagnostics: list[dict] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)  # решение по каждой карточке


class TaskSelector:
    """Отбор карточек: обёртка над нормативным select_task (ТЗ Q5 §A)."""

    def __init__(self, config: YouGileConfig | None = None):
        self.config = config or YouGileConfig()

    def select(self, tasks: list[Task]) -> SelectionResult:
        out = SelectionResult()
        for t in tasks:
            f = facts_from_task(t, self.config)
            sel, code = select_task(f, self.config)
            out.rows.append(
                {
                    "task_uuid": t.uuid,
                    "public_id": t.public_id,
                    "title": t.title,
                    "selection": sel.value,
                    "code": code,
                    "facts": {
                        "correct_board": f.correct_board,
                        "complete": f.complete,
                        "archived": f.archived,
                        "has_explicit_assignment": f.has_explicit_assignment,
                        "terminal_status_conflict": f.terminal_status_conflict,
                    },
                }
            )
            if sel is Selection.SELECTED:
                out.selected.append(t)
            elif sel is Selection.EXCLUDED:
                out.excluded.append(self._ex(t, code))
            else:
                out.diagnostics.append(
                    {
                        "code": code,
                        "message": "selection facts unknown: card not polled",
                        "entity_id": t.public_id or t.uuid,
                        "column_id": t.column_id,
                    }
                )
        # стабильная сортировка: человекочитаемый ID, затем uuid
        out.selected.sort(key=lambda t: (t.public_id or "", t.uuid))
        return out

    @staticmethod
    def _ex(t: Task, reason: str) -> dict:
        return {
            "task_uuid": t.uuid,
            "public_id": t.public_id,
            "title": t.title,
            "reason": reason,
        }
