"""Генератор предварительной сводки опросов (ТЗ §28).

Сводка из плана и тестовых ответов. Случаи «не ответил», «не доставлен»,
«не зарегистрирован» и пр. не объединяются в «Нет ответа». Ответы нескольких
исполнителей одной задачи сохраняются раздельно; противоречащие ответы не
сливаются. Ответ не изменяет YouGile.

Идентичность участника (ревизия 16.12.2026, S1–S3): ключ человека —
«tg:<id>» при сопоставленном Telegram, иначе «name:<raw_name>». Сырой ключ
(member_tg_id, task_uuid) не уникален (стикер «Илья + Лёша» → один tg) и
коллидирует на None; префиксованный ключ устраняет обе проблемы.
Конфликт источников считается только по актуальным ответам (S4/S5):
заменённые (superseded) и устаревшие (stale) версии в конфликт не попадают.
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


def _person_key(person) -> str:
    """Устойчивый ключ идентичности человека (§27.3): tg, затем имя.

    tg_id None не создаёт общего ключа для разных людей: без сопоставленного
    Telegram каждое дословное имя из стикера — отдельная идентичность (S2/S3).
    """
    if person.member_tg_id is not None:
        return f"tg:{person.member_tg_id}"
    return f"name:{person.raw_name or person.member_display_name or '?'}"


class SummaryBuilder:
    """Сборка сводки к собранию."""

    def build(self, plan: SurveyPlan, responses: list[Response]) -> SurveySummary:
        s = SurveySummary(cycle_id=plan.cycle_id, meeting_date=plan.meeting_date)
        # Индекс строк по идентичности (tg, иначе имя) и карточке (§27.3):
        # один человек на одной карточке — ровно одна строка (S1).
        row_index: dict[tuple[str, str], dict] = {}
        for item in plan.items:
            for person in item.assignees:
                key = (_person_key(person), item.task_uuid)
                if key in row_index:
                    continue  # тот же человек на той же карточке — строка есть
                row = self._row_for(plan, item, person)
                s.rows.append(row)
                row_index[key] = row

        # Ответы распределяются по строкам плана; неучтённые — в диагностику.
        matched: dict[tuple[str, str], list[Response]] = {}
        plan_person_keys = {pkey for pkey, _task in row_index}
        for r in responses:
            pkey = _person_key(r.person)
            key = (pkey, r.task_uuid)
            if key in row_index:
                matched.setdefault(key, []).append(r)
            elif pkey not in plan_person_keys:
                s.unknown_responses.append(
                    {
                        "reason": "unknown_person",
                        "task_uuid": r.task_uuid,
                        "person": r.person.raw_name,
                        "state": r.state.value,
                        "comment": r.comment,
                    }
                )
            else:
                s.unknown_responses.append(
                    {
                        "reason": "unknown_task",
                        "task_uuid": r.task_uuid,
                        "person": r.person.raw_name,
                        "state": r.state.value,
                        "comment": r.comment,
                    }
                )

        processed: set[tuple[str, str]] = set()
        for item in plan.items:
            # Конфликт источников: совместные исполнители дали разные
            # актуальные ответы без комментариев — противоречие не сливается
            # (§19/§28.2). Актуальный ответ каждого исполнителя — последняя
            # fresh-версия; superseded/stale в конфликте не участвуют (S4/S5).
            person_keys = list(dict.fromkeys(_person_key(p) for p in item.assignees))
            actuals = [
                actual
                for pkey in person_keys
                if (
                    actual := self._actual_response(
                        matched.get((pkey, item.task_uuid), []), plan.version
                    )
                )
                is not None
            ]
            conflict = self._conflict(actuals, item.task_uuid)
            for pkey in person_keys:
                key = (pkey, item.task_uuid)
                if key not in row_index or key in processed:
                    continue
                processed.add(key)  # повторный item той же карточки — без двойного учёта
                row = row_index[key]
                self._apply_responses(plan, row, matched.get(key, []))
                row["conflict"] = conflict
                self._tally(s, item, row)

        # задачи плана без ответственных уже в excluded; несопоставленные
        # исполнители уже попали в not_polled через _tally — здесь только
        # страховка для элемента вовсе без исполнителей
        for item in plan.items:
            if not item.assignees:
                s.not_polled.append(item.public_id or item.task_uuid)
        # заменённые версии ответов (§19 «изменил ответ») — из строк в общую
        # диагностику сводки
        for row in s.rows:
            for entry in row.pop("_superseded", []):
                s.unknown_responses.append(entry)
        return s

    @staticmethod
    def _actual_response(responses: list[Response], plan_version: int | None) -> Response | None:
        """Актуальный ответ человека: последняя fresh-версия (§19).

        Superseded (заменённые) и stale (чужая plan_version) версии
        актуальны не являются и в конфликт источников не попадают (S4/S5).
        """
        fresh = [r for r in responses if r.plan_version == plan_version]
        return fresh[-1] if fresh else None

    def _apply_responses(self, plan: SurveyPlan, row: dict, responses: list[Response]) -> None:
        """Актуальный ответ — последний по порядку получения; заменённые
        версии и устаревшие plan_version фиксируются в диагностике (§19)."""
        mine = list(responses)
        fresh = [r for r in mine if r.plan_version == plan.version]
        stale = [r for r in mine if r.plan_version != plan.version]
        state = None
        comment = None
        superseded: list[Response] = []
        if fresh:
            actual = fresh[-1]  # участник изменил ответ: актуален последний
            superseded = fresh[:-1]
            state = actual.state
            comment = actual.comment
        if stale:
            note = "устаревшая версия плана; ответ не учитывается"
            comment = (comment + " | " if comment else "") + note
        for old in superseded:
            row.setdefault("_superseded", []).append(
                {
                    "reason": "superseded",
                    "state": old.state.value,
                    "comment": old.comment,
                }
            )
        row["state"] = state.value if state else None
        row["comment"] = comment

    def _row_for(self, plan, item, person) -> dict:
        """Базовая строка плана: delivery отражает доставку, state — ответ
        (заполняется отдельно из ответов, §19)."""
        return {
            "task_uuid": item.task_uuid,
            "public_id": item.public_id,
            "title": item.title,
            "assignee": person.member_display_name or person.raw_name,
            "person_key": _person_key(person),
            "assignee_status": person.status.value,
            "delivery": self._delivery(person, False),
            "state": None,
            "comment": None,
            "url": item.url,
            "conflict": False,
        }

    @staticmethod
    def _delivery(person, has_answer: bool) -> str:
        # Состояние доставки описывает доставку опроса, а не наличие ответа:
        # для допущенного получателя опрос считается доставленным; наличие
        # ответа описывается отдельным полем state (§19 сводки).
        del has_answer  # параметр оставлен для совместимости подписи
        if person.status is RecipientStatus.RESOLVED:
            return DeliveryState.DELIVERED.value
        if person.status in (RecipientStatus.NOT_ADMITTED, RecipientStatus.DM_UNAVAILABLE):
            return DeliveryState.NOT_DELIVERED.value
        return DeliveryState.NOT_PLANNED.value

    @staticmethod
    def _conflict(responses: list[Response], task_uuid: str) -> bool:
        """Противоречащие ответы совместных исполнителей не сливаются.

        Семантика «противоречия» (S6, §19/§28.2): конфликт — разные state
        у актуальных ответов разных исполнителей одной задачи при отсутствии
        комментария; ответ с комментарием противоречием не считается —
        человек пояснил статус. На вход подаются только актуальные ответы
        (см. _actual_response): superseded/stale ложных конфликтов не дают.
        """
        states = set()
        for r in responses:
            if r.task_uuid == task_uuid and r.comment is None:
                states.add(r.state)
        return len(states) > 1

    def _tally(self, s: SurveySummary, item, row: dict) -> None:
        pid = item.public_id or item.task_uuid
        # Корзина — список карточек: одна карточка попадает в корзину один раз,
        # даже если исполнителей у неё несколько (S2: две строки одного
        # нерезолвленного человека не дублируют «u1,u1»; S1: без двойного счёта).
        if row["state"] == AnswerState.ANSWERED.value:
            if pid not in s.answered:
                s.answered.append(pid)
        elif row["state"] == AnswerState.PARTIALLY_ANSWERED.value:
            if pid not in s.partially:
                s.partially.append(pid)
        elif row["delivery"] == DeliveryState.NOT_DELIVERED.value or row["assignee_status"] in (
            RecipientStatus.NOT_ADMITTED.value,
            RecipientStatus.DM_UNAVAILABLE.value,
            RecipientStatus.NOT_REGISTERED.value,
            RecipientStatus.AMBIGUOUS_PERSON.value,
            RecipientStatus.CONFLICTING_ASSIGNMENT.value,
        ):
            if pid not in s.not_polled:
                s.not_polled.append(pid)
        else:
            if pid not in s.no_response:
                s.no_response.append(pid)


def render_summary_text(summary: SurveySummary) -> str:
    """Предпочтительное представление сводки (ТЗ §28.2).

    Дедупликация отображения — по идентичности (person_key), а не по
    отображаемому имени (S7): два разных исполнителя с одинаковым именем
    не сливаются в тексте.
    """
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
        key = (row["task_uuid"], row.get("person_key", row["assignee"]))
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
