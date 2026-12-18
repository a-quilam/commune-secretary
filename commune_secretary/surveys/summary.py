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

from datetime import datetime, time, timedelta

from .models import (
    AnswerState,
    DeliveryState,
    PollFacts,
    Response,
    SurveyPlan,
    SurveySummary,
)
from .planning import poll_row_key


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
        # NO_RESPONSE допустим только при доказанной доставке; иначе не
        # выставляем ложный публичный статус «нет ответа»
        if state is AnswerState.NO_RESPONSE and row.get("delivery") != "delivered":
            state = None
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
        gate = self._gate_assignment(item, person)
        return {
            "task_uuid": item.task_uuid,
            "public_id": item.public_id,
            "title": item.title,
            "assignee": person.member_display_name or person.raw_name,
            "person_key": _person_key(person),
            "assignee_status": person.status.value,
            "delivery": self._delivery(person, False, gate),
            "state": None,
            "comment": None,
            "url": item.url,
            "conflict": False,
        }

    @staticmethod
    def _gate_assignment(item, person):
        """Назначение строгого гейта Q5 §E для строки (None — доказательства нет).

        Сопоставление идёт по фактам ``Assignment``: установленный tg_user_id
        для resolved-назначения, raw_source для несопоставленного/неоднозначного
        имени, ``yougile_user:<uid>`` для нативного uid вне карты, единственное
        conflict-назначение для конфликта источников. Совместимый старый план
        без ``assignments`` доказательства допуска не содержит (Q6 §4.2).
        """
        assignments = list(getattr(item, "assignments", None) or [])
        if not assignments:
            return None
        if person.member_tg_id is not None:
            for a in assignments:
                if a.tg_user_id == person.member_tg_id and a.identity_status == "resolved":
                    return a
        raw = person.raw_name
        if raw:
            for a in assignments:
                if a.raw_source == raw and a.identity_status in ("unresolved", "ambiguous"):
                    return a
        for cand in person.candidates or ():
            if isinstance(cand, str) and cand.startswith("yougile_user:"):
                uid = cand.split(":", 1)[1]
                for a in assignments:
                    if a.raw_source == f"yougile:{uid}":
                        return a
        if len(assignments) == 1 and assignments[0].identity_status == "conflict":
            return assignments[0]
        return None

    @staticmethod
    def _delivery(person, has_answer: bool = False, assignment=None) -> str:
        # Q5 §G, Q6 §4.2: допуск берётся из строгого гейта (Assignment
        # плана), а не из PersonRef.status: RESOLVED — установленный ID,
        # не право рассылки. Факта подтверждённой доставки совместимый API
        # не получает, поэтому доставляемому по гейту получателю
        # соответствует только PREPARED (DELIVERED здесь не выставляется).
        del has_answer  # параметр оставлен для совместимости подписи
        if assignment is None:
            return DeliveryState.NOT_PLANNED.value
        if assignment.delivery_eligible:
            return DeliveryState.PREPARED.value
        if assignment.excluded_reason in ("NOT_ADMITTED", "DM_UNAVAILABLE"):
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
        # Q5 §G / Q6 §4.3: ветка no_response допустима только при доказанном
        # факте доставки и отсутствии валидного ответа. prepared (черновик
        # готов), not_planned и not_delivered — «не опрошен», не «не ответил».
        if row["state"] == AnswerState.ANSWERED.value:
            if pid not in s.answered:
                s.answered.append(pid)
        elif row["state"] == AnswerState.PARTIALLY_ANSWERED.value:
            if pid not in s.partially:
                s.partially.append(pid)
        elif (
            row["state"] == AnswerState.NO_RESPONSE.value
            and row["delivery"] == DeliveryState.DELIVERED.value
        ):
            # явный no-response учитывается только при доказанной доставке
            if pid not in s.no_response:
                s.no_response.append(pid)
        elif row["delivery"] == DeliveryState.DELIVERED.value and row["state"] is None:
            if pid not in s.no_response:
                s.no_response.append(pid)
        else:
            if pid not in s.not_polled:
                s.not_polled.append(pid)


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


# ==== Q5 §G: агрегат по получателю, дедлайн, сценарии §11.3 ====

_DELIVERY_STATES = ("not_planned", "prepared", "failed", "unknown", "delivered")
_ANSWER_STATES = ("none", "partial", "complete")


def aggregate_recipient(rows: tuple[PollFacts, ...]) -> dict:
    """Сводка одного получателя по §11.2 (ТЗ Q5 §G).

    Дубликат task_uuid -> ValueError("duplicate expected task"). Delivery и
    Answer независимы: RESOLVED/can_dm не доказывают доставку. Статус:
    answered | partially_answered | no_response | not_polled; dry-run без
    моделирования доставки (все prepared) -> not_polled, никто не «не
    ответивший». Ответ без доставки -> invalid-счётчик, без искусственного
    receipt.
    """
    seen: set[str] = set()
    for r in rows:
        if r.task_uuid in seen:
            raise ValueError("duplicate expected task")
        seen.add(r.task_uuid)

    counters = {
        "expected": len(rows),
        "delivered": 0,
        "prepared": 0,
        "not_planned": 0,
        "failed_delivery": 0,
        "unknown_delivery": 0,
        "completed": 0,
        "partial": 0,
        "no_response": 0,
        "invalid": 0,
    }
    for r in rows:
        if r.delivery not in _DELIVERY_STATES or r.answer not in _ANSWER_STATES:
            counters["invalid"] += 1
            continue
        is_invalid = r.invalid or (r.delivery != "delivered" and r.answer != "none")
        if is_invalid:
            counters["invalid"] += 1  # ответ без доставки — только диагностика
        if r.delivery == "delivered":
            counters["delivered"] += 1
        elif r.delivery == "prepared":
            counters["prepared"] += 1
        elif r.delivery == "not_planned":
            counters["not_planned"] += 1
        elif r.delivery == "failed":
            counters["failed_delivery"] += 1
        elif r.delivery == "unknown":
            counters["unknown_delivery"] += 1
        if r.answer == "complete":
            counters["completed"] += 1  # факт ответа отдельно (ТЗ §97: раздельные счётчики)
        elif r.answer == "partial":
            counters["partial"] += 1
        if not is_invalid and r.delivery == "delivered" and r.answer == "none":
            counters["no_response"] += 1

    delivered_rows = [r for r in rows if r.delivery == "delivered"]
    if any(r.answer == "complete" for r in delivered_rows):
        status = "answered"
    elif any(r.answer == "partial" for r in delivered_rows):
        status = "partially_answered"
    elif delivered_rows and all(r.answer == "none" for r in delivered_rows):
        status = "no_response"
    else:
        status = "not_polled"
    return {"status": status, **counters}


def surveys_deadline(now: datetime) -> datetime:
    """Строгий дедлайн ответа (ТЗ Q5 §G): вторник 21:30 MSK, t < deadline.

    Часовой пояс фиксированный (Europe/Moscow); текущее время процесса не
    используется — now передаётся через Clock (в тестах FakeClock). В зазоре
    вторника 21:30..22:00 (конец цикла до старта нового) ответ отвергается.
    """
    from zoneinfo import ZoneInfo

    msk = ZoneInfo("Europe/Moscow")
    local = now.astimezone(msk)
    d = local.date()
    days_since_tue = (d.weekday() - 1) % 7  # вторник текущей недели
    d0 = datetime.combine(d - timedelta(days=days_since_tue), time(21, 30), tzinfo=msk)
    if local < d0:
        return d0  # будущий дедлайн текущего цикла
    if local < d0.replace(hour=22, minute=0):
        return d0  # зазор вт 21:30..22:00: t >= deadline -> отвергнуто
    return d0 + timedelta(days=7)  # новый цикл: дедлайн следующего вторника


def accept_response_at(now: datetime) -> bool:
    """Ответ принимается строго ДО вторника 21:30 MSK; при t == deadline — нет."""
    return now < surveys_deadline(now)


class AnswerAcceptor:
    """Приём ответов по ключу (cycle_id, plan_version, task_uuid, tg_user_id).

    Чужой цикл / старая версия / неизвестный UUID / чужой получатель ->
    отвергнуты с диагностикой (ТЗ Q5 §G). Повтор идентичного ответа
    идемпотентен; иной payload — диагностируемый конфликт. Дедлайн — строго
    t < вторник 21:30 MSK через переданный момент времени (Clock в тестах),
    не текущее время процесса. Никакого write-back.
    """

    def __init__(self, plan, *, ready: dict[int, list] | None = None):
        self.plan = plan
        from .planning import ready_groups

        self.ready = ready if ready is not None else ready_groups(plan)[0]
        self.known_uuids = {it.task_uuid for it in plan.items}
        self._received: dict[tuple, list[dict]] = {}

    def accept(
        self,
        *,
        cycle_id: str,
        plan_version: int,
        task_uuid: str,
        tg_user_id: int,
        payload: dict,
        now: datetime,
    ) -> tuple[bool, str]:
        """Приём ответа; момент now обязателен — дедлайн проверяется всегда."""
        if cycle_id != self.plan.cycle_id:
            return False, "foreign_cycle"
        if plan_version != self.plan.version:
            return False, "stale_plan_version"
        if task_uuid not in self.known_uuids:
            return False, "unknown_task"
        if tg_user_id not in self.ready or task_uuid not in {
            i.task_uuid for i in self.ready[tg_user_id]
        }:
            return False, "unknown_recipient"
        if not accept_response_at(now):
            return False, "deadline_passed"
        key = poll_row_key(cycle_id, plan_version, task_uuid, tg_user_id)
        prev = self._received.get(key)
        if prev:
            if prev[-1] == payload:
                return True, "idempotent"  # повтор идентичного ответа — без изменений
            return False, "conflicting_payload"  # иной payload — конфликт
        self._received[key] = [dict(payload)]
        return True, "accepted"


def build_scenario_facts(
    plan,
    scenario: str,
    *,
    clock=None,
) -> tuple[dict[int, list[PollFacts]], list[dict]]:
    """Детерминированные факты сценария §11.3 (ТЗ Q5 §G).

    Возвращает (факты по каждому delivery_eligible получателю — ключ
    числовой tg id, события-диагностики сценария). Никакой сети и
    настоящей доставки: delivery только синтетический.
    """
    from .planning import ready_groups

    ready, conflicts = ready_groups(plan)
    facts: dict[int, list[PollFacts]] = {}
    events: list[dict] = []
    for tg_id, items in sorted(ready.items()):
        rows: list[PollFacts] = []
        for item in items:
            if scenario == "s01_dry_run":
                rows.append(PollFacts(task_uuid=item.task_uuid, delivery="prepared"))
            elif scenario == "s02_all_answered":
                rows.append(
                    PollFacts(task_uuid=item.task_uuid, delivery="delivered", answer="complete")
                )
            elif scenario == "s03_no_responses":
                rows.append(PollFacts(task_uuid=item.task_uuid, delivery="delivered"))
            elif scenario == "s04_partial":
                rows.append(
                    PollFacts(task_uuid=item.task_uuid, delivery="delivered", answer="partial")
                )
            elif scenario == "s05_answer_without_delivery":
                rows.append(
                    PollFacts(
                        task_uuid=item.task_uuid,
                        delivery="prepared",
                        answer="complete",
                        invalid=True,
                    )
                )
                events.append(
                    {"code": "invalid_answer_without_delivery", "task_uuid": item.task_uuid}
                )
            elif scenario == "s06_delivery_failed":
                rows.append(PollFacts(task_uuid=item.task_uuid, delivery="failed"))
            elif scenario == "s07_delivery_unknown":
                rows.append(PollFacts(task_uuid=item.task_uuid, delivery="unknown"))
            else:
                raise ValueError(f"unknown scenario: {scenario}")
        facts[tg_id] = rows
    for c in conflicts:
        events.append({"code": c["code"], "task_uuid": c["task_uuid"]})
    return facts, events
