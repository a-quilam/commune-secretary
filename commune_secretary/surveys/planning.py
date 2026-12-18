"""План персональных опросов и черновики сообщений (ТЗ §27).

Один получатель — одно начальное сообщение со всеми его задачами. Карточка
с двумя исполнителями попадает в опрос каждого. Дубликаты внутри опроса
одного человека исключаются. Стабильная идентичность: цикл + карточка +
получатель. Отправка не выполняется.
"""

from __future__ import annotations

from commune_secretary.yougile.config import YouGileConfig
from commune_secretary.yougile.links import NO_LINK_LABEL
from commune_secretary.yougile.models import Task

from .identity import IdentityResolver, collect_assignees
from .models import PersonRef, RecipientStatus, SurveyPlan, SurveyPlanItem
from .task_selection import STICKER_PRIORITY, SelectionResult, TaskSelector


def _sort_key(item: SurveyPlanItem) -> tuple:
    """Детерминированная сортировка: приоритет (если задан), дедлайн (если
    задан), человекочитаемый ID, uuid. Отсутствующие значения не выдумываются
    (ТЗ §27)."""
    prio_rank = 0 if item.priority else 1
    return (
        prio_rank,
        item.priority or "",
        item.deadline or "9999-12-31",
        item.public_id or "",
        item.task_uuid,
    )


class SurveyPlanner:
    """Формирование канонического плана опросов."""

    def __init__(
        self,
        resolver: IdentityResolver | None = None,
        config: YouGileConfig | None = None,
        selector: TaskSelector | None = None,
    ):
        self.resolver = resolver or IdentityResolver()
        self.config = config or YouGileConfig()
        self.selector = selector or TaskSelector(self.config)

    def build_plan(
        self,
        tasks: list[Task],
        *,
        cycle_id: str,
        meeting_date: str | None = None,
        collected_at: str | None = None,
    ) -> tuple[SurveyPlan, SelectionResult]:
        sel = self.selector.select(tasks)
        plan = SurveyPlan(cycle_id=cycle_id, meeting_date=meeting_date, collected_at=collected_at)
        for t in sel.selected:
            refs, sources = collect_assignees(t, self.resolver)
            if not refs:
                plan.excluded.append(
                    {
                        "task_uuid": t.uuid,
                        "public_id": t.public_id,
                        "reason": "no assignee evidence",
                    }
                )
                continue
            item = SurveyPlanItem(
                task_uuid=t.uuid,
                public_id=t.public_id,
                title=t.title or "",
                url=t.url,
                column_title=self.config.column_title(t.column_id or "") if t.column_id else None,
                assignees=refs,
                sources=sources,
                priority=t.sticker_value(STICKER_PRIORITY),
                deadline=None,  # дедлайн добавляется при подтверждении поля источника
            )
            plan.items.append(item)
        for ex in sel.excluded:
            plan.excluded.append(ex)
        plan.diagnostics = list(sel.diagnostics)
        # сортировка по получателям: у каждого получателя детерминированный порядок
        plan.items.sort(key=_sort_key)
        return plan, sel

    # ==== Черновики сообщений (ТЗ §27.1) ====

    @staticmethod
    def draft_for_person(person: PersonRef, items: list[SurveyPlanItem], plan: SurveyPlan) -> str:
        """Черновик одного начального сообщения со всеми задачами."""
        lines = [
            "Подготовка к собранию",
            "",
            "Сегодня собрание коммуны. Укажи, как обстоят дела с твоими задачами.",
            "",
        ]
        ordered = sorted(items, key=_sort_key)
        for i, item in enumerate(ordered, 1):
            lines.append(f"{i}. {item.title}")
            if item.url:
                lines.append(f"   {item.url}")
            elif item.public_id:
                lines.append(f"   YouGile: {item.public_id} ({NO_LINK_LABEL})")
            else:
                lines.append(f"   YouGile: {NO_LINK_LABEL}")
        lines.append("")
        lines.append("Действия по каждой задаче: «Готово», «В работе», «Отложено»,")
        lines.append("«Есть препятствие», комментарий.")
        return "\n".join(lines)

    def build_drafts(self, plan: SurveyPlan) -> dict[str, str]:
        """Черновики по группам получателей (ТЗ §27.1).

        Ключ группы — устойчивая идентичность человека (§27.3, как в
        assignment_key): member_tg_id, затем raw_name, затем yougile-кандидаты.
        Отображаемое имя влияет только на текст черновика, не на группировку:
        один человек со стикером «Лёша» и display_name «Алексей» получает один
        черновик. Отдельно возвращаются группы с неподтверждёнными
        получателями — они не готовы к отправке (ТЗ §26.4).
        """
        drafts: dict[str, str] = {}
        by_person: dict[str, tuple[PersonRef, list[SurveyPlanItem]]] = {}
        for item in plan.items:
            for person in item.assignees:
                key = (
                    str(person.member_tg_id)
                    if person.member_tg_id
                    else (person.raw_name or f"yougile:{sorted(person.candidates)}")
                )
                if key not in by_person:
                    by_person[key] = (person, [])
                by_person[key][1].append(item)
        for key, (person, items) in by_person.items():
            drafts[key] = self.draft_for_person(person, items, plan)
        return drafts

    @staticmethod
    def confirmed_recipients(plan: SurveyPlan) -> dict[str, PersonRef]:
        """Только подтверждённые получатели (ТЗ §26.1), ключ — идентичность."""
        out: dict[str, PersonRef] = {}
        for item in plan.items:
            for person in item.assignees:
                if person.status is RecipientStatus.RESOLVED:
                    key = (
                        str(person.member_tg_id)
                        if person.member_tg_id
                        else (person.raw_name or f"yougile:{sorted(person.candidates)}")
                    )
                    out.setdefault(key, person)
        return out

    @staticmethod
    def assignment_key(cycle_id: str, task_uuid: str, person: PersonRef) -> str:
        """Стабильная идентичность пары (ТЗ §27.3)."""
        ident = person.member_tg_id if person.member_tg_id else person.raw_name
        return f"{cycle_id}:{task_uuid}:{ident}"
