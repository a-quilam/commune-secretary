"""Генератор предварительной сводки опросов (ТЗ §28).

Сводка из плана и тестовых ответов. Случаи «не ответил», «не доставлен»,
«не зарегистрирован» и пр. не объединяются в «Нет ответа». Ответы нескольких
исполнителей одной задачи сохраняются раздельно; противоречащие ответы не
сливаются. Ответ не изменяет YouGile.
"""

from __future__ import annotations

from .models import (
    AnswerState,
    DeliveryState,
    RecipientStatus,
    Response,
    SurveyPlan,
    SurveySummary,
)


class SummaryBuilder:
    """Сборка сводки к собранию."""

    def build(self, plan: SurveyPlan, responses: list[Response]) -> SurveySummary:
        s = SurveySummary(cycle_id=plan.cycle_id, meeting_date=plan.meeting_date)
        by_task: dict[str, list[Response]] = {}
        for r in responses:
            by_task.setdefault(r.task_uuid, []).append(r)

        for item in plan.items:
            for person in item.assignees:
                row = self._row_for(plan, item, person, by_task.get(item.task_uuid, []))
                s.rows.append(row)
                self._tally(s, item, person, row)

        # задачи плана без ответственных уже в excluded; здесь же фиксируем
        # задания, у которых все исполнители несопоставлены
        for item in plan.items:
            if all(p.status is not RecipientStatus.RESOLVED for p in item.assignees):
                s.not_polled.append(item.public_id or item.task_uuid)
        return s

    def _row_for(self, plan: SurveyPlan, item, person, responses: list[Response]) -> dict:
        mine = [
            r
            for r in responses
            if r.person.raw_name == person.raw_name and r.person.member_tg_id == person.member_tg_id
        ]
        fresh = [r for r in mine if r.plan_version == plan.version]
        stale = [r for r in mine if r.plan_version != plan.version]
        state = None
        comment = None
        if fresh:
            states = {r.state for r in fresh}
            if AnswerState.ANSWERED in states:
                state = AnswerState.ANSWERED
            elif len(fresh) == len(states) and states == {AnswerState.PARTIALLY_ANSWERED}:
                state = AnswerState.PARTIALLY_ANSWERED
            else:
                state = (
                    AnswerState.PARTIALLY_ANSWERED
                    if AnswerState.PARTIALLY_ANSWERED in states
                    else None
                )
            comments = [r.comment for r in fresh if r.comment]
            comment = " | ".join(comments) if comments else None
        if stale:
            note = "устаревшая версия плана; ответ не учитывается"
            comment = (comment + " | " if comment else "") + note
        return {
            "task_uuid": item.task_uuid,
            "public_id": item.public_id,
            "title": item.title,
            "assignee": person.member_display_name or person.raw_name,
            "assignee_status": person.status.value,
            "delivery": self._delivery(person, state is not None),
            "state": state.value if state else None,
            "comment": comment,
            "url": item.url,
            "conflict": self._conflict(responses, item.task_uuid),
        }

    @staticmethod
    def _delivery(person, has_answer: bool) -> str:
        if person.status is RecipientStatus.RESOLVED:
            return (
                DeliveryState.DELIVERED.value
                if has_answer or has_answer is not None
                else DeliveryState.DELIVERED.value
            )
        if person.status in (RecipientStatus.NOT_ADMITTED, RecipientStatus.DM_UNAVAILABLE):
            return DeliveryState.NOT_DELIVERED.value
        return DeliveryState.NOT_PLANNED.value

    @staticmethod
    def _conflict(responses: list[Response], task_uuid: str) -> bool:
        """Противоречащие ответы совместных исполнителей не сливаются."""
        states = set()
        for r in responses:
            if r.task_uuid == task_uuid and r.comment is None:
                states.add(r.state)
        return len(states) > 1

    def _tally(self, s: SurveySummary, item, person, row: dict) -> None:
        pid = item.public_id or item.task_uuid
        if row["state"] == AnswerState.ANSWERED.value:
            s.answered.append(pid)
        elif row["state"] == AnswerState.PARTIALLY_ANSWERED.value:
            s.partially.append(pid)
        elif row["delivery"] == DeliveryState.NOT_DELIVERED.value or row["assignee_status"] in (
            RecipientStatus.NOT_ADMITTED.value,
            RecipientStatus.DM_UNAVAILABLE.value,
            RecipientStatus.NOT_REGISTERED.value,
            RecipientStatus.AMBIGUOUS_PERSON.value,
            RecipientStatus.CONFLICTING_ASSIGNMENT.value,
        ):
            s.not_polled.append(pid)
        else:
            s.no_response.append(pid)


def render_summary_text(summary: SurveySummary) -> str:
    """Предпочтительное представление сводки (ТЗ §28.2)."""
    lines = [
        "Сводка по задачам к собранию",
        "",
    ]
    lines.append(f"Ответили: {', '.join(_uniq(summary.answered)) or '—'}")
    lines.append(f"Ответили частично: {', '.join(_uniq(summary.partially)) or '—'}")
    lines.append(f"Не ответили: {', '.join(_uniq(summary.no_response)) or '—'}")
    lines.append(f"Не удалось опросить: {', '.join(_uniq(summary.not_polled)) or '—'}")
    lines.append("")
    seen: set[tuple] = set()
    for row in summary.rows:
        key = (row["task_uuid"], row["assignee"])
        if key in seen:
            continue
        seen.add(key)
        lines.append(row["title"])
        lines.append(f"Ответственный: {row['assignee']}")
        lines.append(f"Сообщённый статус: {row['state'] or '—'}")
        if row["comment"]:
            lines.append(f"Комментарий: {row['comment']}")
        if row["url"]:
            lines.append(row["url"])
        elif row["public_id"]:
            lines.append(f"YouGile: {row['public_id']}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def _uniq(seq: list[str]) -> list[str]:
    return list(dict.fromkeys(seq))
