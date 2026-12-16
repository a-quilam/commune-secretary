"""Отбор задач для опросов (ТЗ §25.1).

Исходные фильтры: нужный проект/доска, complete=false, archived=false.
Продуктовый отбор: «В работе», «Ждут», «Свободные задачи» при явном
ответственном. «Перенос», «Новые вопросы», «Обсуждено» не включаются
автоматически; явно назначенные исполнители там — отдельная диагностика.
Имя человека в описании не делает карточку предметом опроса.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from commune_secretary.yougile.config import (
    COL_DISCUSSED,
    COL_FREE_TASKS,
    COL_IN_WORK,
    COL_NEW_QUESTIONS,
    COL_TRANSFER,
    COL_WAITING,
    YouGileConfig,
)
from commune_secretary.yougile.models import Task

STICKER_ASSIGNEE = "067b1910-403f-481f-84a5-2bcc1438ca4d"  # «Ответственный»
STICKER_PRIORITY = "40856c96-3262-4eb5-9c52-541c10be7c57"  # «Приоритет»


@dataclass
class SelectionResult:
    """Результат отбора: включённые и исключённые с причинами (ТЗ §27)."""

    selected: list[Task] = field(default_factory=list)
    excluded: list[dict] = field(default_factory=list)
    diagnostics: list[dict] = field(default_factory=list)


class TaskSelector:
    """Продуктовый отбор карточек для опросов."""

    def __init__(self, config: YouGileConfig | None = None):
        self.config = config or YouGileConfig()

    def select(self, tasks: list[Task]) -> SelectionResult:
        out = SelectionResult()
        for t in tasks:
            reasons: list[str] = []
            # исходные фильтры (ТЗ §25.1)
            if t.completed is True:
                out.excluded.append(self._ex(t, "completed=true"))
                continue
            if t.archived is True:
                out.excluded.append(self._ex(t, "archived=true"))
                continue
            if t.column_id not in (None,) and t.column_id not in {c.uuid for c in self.config.columns}:
                out.excluded.append(self._ex(t, "column outside configured board columns"))
                continue

            has_sticker_assignee = bool(t.sticker_value(STICKER_ASSIGNEE))
            has_standard = bool(t.assignee_user_ids)

            if t.column_id == COL_IN_WORK:
                ok = True
            elif t.column_id == COL_WAITING:
                ok = True
            elif t.column_id == COL_FREE_TASKS:
                # «Свободные задачи» — только при явно указанном ответственном
                if has_sticker_assignee or has_standard:
                    ok = True
                else:
                    out.excluded.append(self._ex(t, "free task without explicit assignee"))
                    continue
            else:
                # «Перенос»/«Новые вопросы»/«Обсуждено»/прочие: не включаются
                out.excluded.append(self._ex(t, f"column {t.column_id} not polled"))
                if has_sticker_assignee or has_standard:
                    # явно назначенные в нетипичной колонке — диагностика (ТЗ §25.1)
                    out.diagnostics.append(
                        {
                            "code": "ASSIGNEE_SOURCE_CONFLICT",
                            "message": "explicit assignee in non-polled column",
                            "entity_id": t.public_id or t.uuid,
                            "column_id": t.column_id,
                        }
                    )
                continue

            # конфликт колонка/выполненность сохраняется с диагностикой (ТЗ §8.5)
            if t.completed is True and ok:
                out.diagnostics.append(
                    {"code": "TASK_STATE_CONFLICT", "message": "completed flag with polled column", "entity_id": t.public_id or t.uuid}
                )
            out.selected.append(t)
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
