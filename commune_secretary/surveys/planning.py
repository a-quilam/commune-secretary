"""План персональных опросов и черновики сообщений (ТЗ §27, Q5 §E–F).

Один SurveyPlanItem на каждое отобранное поручение — даже без готового
адресата (незавершённые поручения без исполнителя остаются в списке задач,
требующих внимания, но не порождают адресата — Q5 §A). Группировка и ключ
строки опроса — только по числовому tg_user_id. Отправка не выполняется:
dry_run=True, actual_delivery=False.
"""

from __future__ import annotations

import re

from commune_secretary.domain import MembershipState
from commune_secretary.membership import is_admitted
from commune_secretary.yougile.config import YouGileConfig
from commune_secretary.yougile.links import NO_LINK_LABEL
from commune_secretary.yougile.models import Task

from .identity import (
    IdentityResolver,
    MemberView,
    build_name_index,
    membership_state_enum,
    normalize_name,
    split_assignees,
)
from .models import (
    AnswerState,
    Assignment,
    IdentitySet,
    PersonRef,
    RecipientStatus,
    SurveyPlan,
    SurveyPlanItem,
)
from .task_selection import (
    STICKER_ASSIGNEE,
    STICKER_PRIORITY,
    SelectionResult,
    TaskSelector,
)

_DIGITS = re.compile(r"(\d+)")


def stable_task_sort_key(public_id: str | None, uuid: str) -> tuple:
    """Натуральная сортировка публичного ID (ТЗ Q5 §E): RNDM-9 перед RNDM-10.

    UUID — tie-breaker. Числовые фрагменты сравниваются как числа.
    """
    pid = public_id or ""

    def chunks(s: str) -> tuple:
        parts = []
        for p in _DIGITS.split(s):
            if p == "":
                continue
            parts.append((int(p), "") if p.isdigit() else (-1, p))
        return tuple(parts)

    return (chunks(pid), uuid)


def _sort_key(item: SurveyPlanItem) -> tuple:
    """Детерминированная сортировка черновика: приоритет/дедлайн (если есть),
    затем натуральный публичный ID и uuid. Отсутствующие значения не
    выдумываются (ТЗ §27)."""
    prio_rank = 0 if item.priority else 1
    return (
        prio_rank,
        item.priority or "",
        item.deadline or "9999-12-31",
    ) + stable_task_sort_key(item.public_id, item.task_uuid)


def poll_row_key(cycle_id: str, plan_version: int, task_uuid: str, tg_user_id: int) -> tuple:
    """Ключ строки опроса (ТЗ Q5 §E): (cycle_id, plan_version, task_uuid, tg_user_id)."""
    return (cycle_id, plan_version, task_uuid, tg_user_id)


def _item_signature(item: SurveyPlanItem) -> tuple:
    """Подпись для сравнения дублей карточки (ТЗ Q5 §E)."""
    ids = tuple(sorted(a.tg_user_id for a in item.assignments if a.tg_user_id is not None))
    return (item.task_uuid, item.public_id, item.title, item.column_title, ids)


def ready_groups(plan: SurveyPlan) -> tuple[dict[int, list[SurveyPlanItem]], list[dict]]:
    """Готовый план по числовому tg_user_id (ТЗ Q5 §E).

    Конфликт дублей task_uuid (разное содержимое) — карточка исключается из
    готового плана с диагностической записью; остальные опросы не рушатся.
    Идентичный дубль — одна строка. Пустой/неизвестный ключ не допускается.
    """
    by_uuid: dict[str, list[SurveyPlanItem]] = {}
    for it in plan.items:
        by_uuid.setdefault(it.task_uuid, []).append(it)
    ready: dict[int, list[SurveyPlanItem]] = {}
    conflicts: list[dict] = []
    for uuid, lst in by_uuid.items():
        if len(lst) > 1:
            sigs = {_item_signature(i) for i in lst}
            if len(sigs) > 1:
                conflicts.append(
                    {
                        "code": "DUPLICATE_TASK_CONFLICT",
                        "task_uuid": uuid,
                        "copies": len(lst),
                        "message": "duplicate task_uuid with different content",
                    }
                )
                continue
            lst = [lst[0]]  # идентичный дубль — одна строка
        it = lst[0]
        for a in it.assignments:
            if a.delivery_eligible and isinstance(a.tg_user_id, int):
                ready.setdefault(a.tg_user_id, []).append(it)
    for tid in ready:
        ready[tid].sort(key=_sort_key)
    return ready, conflicts


class SurveyPlanner:
    """Формирование канонического плана опросов (ТЗ §27, Q5 §E)."""

    def __init__(
        self,
        resolver: IdentityResolver | None = None,
        config: YouGileConfig | None = None,
        selector: TaskSelector | None = None,
        admin_id: int | None = None,
    ):
        self.resolver = resolver or IdentityResolver()
        self.config = config or YouGileConfig()
        self.selector = selector or TaskSelector(self.config)
        self.admin_id = admin_id
        self._member_views: dict[int, MemberView] = {}
        for m in self.resolver.roster:
            tid = getattr(m, "tg_user_id", None)
            if tid is None:
                continue
            state = membership_state_enum(getattr(m, "membership_state", None))
            can_dm = getattr(m, "can_dm", None)
            self._member_views[tid] = MemberView(
                tg_user_id=tid,
                display_name=getattr(m, "display_name", None),
                names=tuple(getattr(m, "all_names", None) or ()),
                membership_state=state,
                can_dm=can_dm if isinstance(can_dm, bool) else None,
            )
        self._name_index = build_name_index(self.resolver.roster)

    # ==== Идентичность назначений (Q5 §D) ====

    def _sticker_identity(self, t: Task) -> tuple[IdentitySet, list[tuple[str, str]]]:
        """IdentitySet стикера + (raw, статус) по каждому имени."""
        raw = t.stickers.get(STICKER_ASSIGNEE)
        if raw is None:
            return IdentitySet(present=False), []
        parts = split_assignees(raw)
        # пустая часть после «+» — диагностика исходного значения (Q5 §D)
        empties = len([p for p in raw.split("+") if not p.strip()])
        ids_all: set[int] = set()
        unresolved: list[str] = []
        per_name: list[tuple[str, str]] = []
        for name in parts:
            ids = self._name_index.get(normalize_name(name), set())
            if len(ids) == 1:
                ids_all |= ids
                per_name.append((name, "resolved"))
            elif len(ids) > 1:
                unresolved.append(name)
                per_name.append((name, "ambiguous"))
            else:
                unresolved.append(name)
                per_name.append((name, "unresolved"))
        for _ in range(empties):
            per_name.append(("", "empty_part"))
        return (
            IdentitySet(
                ids=frozenset(ids_all),
                unresolved=tuple(unresolved),
                # present = источник содержит назначение; полученный пустой
                # стикер — это «нет назначения», а не неполнота (Q5 §D)
                present=bool(ids_all or unresolved),
                complete=True,
            ),
            per_name,
        )

    def _native_identity(self, t: Task) -> tuple[IdentitySet, list[tuple[str, str]]]:
        """IdentitySet assignedUserIds + (uid, статус); карта обязательна (Q5 §C):
        отсутствующая карта = пустая, без auto-match по именам."""
        uids = list(t.assignee_user_ids)
        # источник получен, когда карточка построена из ответа источника:
        # полученный пустой список — это «пусто», а не «не получено» (Q5 §D)
        obtained = bool(uids) or t.raw is not None
        if not obtained:
            return IdentitySet(present=False), []
        ids: set[int] = set()
        unresolved: list[str] = []
        per_uid: list[tuple[str, str]] = []
        for uid in uids:
            tid = self.resolver.yougile_user_map.get(uid)
            if tid is None:
                unresolved.append(f"yougile:{uid}")
                per_uid.append((uid, "unmapped"))
            else:
                ids.add(int(tid))
                per_uid.append((uid, "resolved"))
        complete = not any(s == "unmapped" for _, s in per_uid)
        return (
            IdentitySet(
                ids=frozenset(ids),
                unresolved=tuple(unresolved),
                # present = источник содержит назначение (Q5 §D): полученный
                # пустой assignedUserIds — «нет назначения», не неполнота
                present=bool(ids or unresolved),
                complete=complete,
            ),
            per_uid,
        )

    def _assignment_for_id(
        self,
        tg_id: int,
        *,
        source_kind: str = "merged",
        raw_source: str | None = None,
        extra_unresolved: tuple[str, ...] = (),
    ) -> Assignment:
        view = self._member_views.get(tg_id)
        admitted = is_admitted(view.as_admission_member() if view else None, self.admin_id)
        can_dm = view.can_dm if view else None
        a = Assignment(
            raw_source=raw_source,
            source_kind=source_kind,
            identity_status="resolved",
            identity=IdentitySet(
                ids=frozenset({tg_id}),
                unresolved=extra_unresolved,
                present=True,
                complete=not extra_unresolved,
            ),
            tg_user_id=tg_id,
            admitted=admitted,
            can_dm=can_dm,
        )
        if not admitted:
            a.excluded_reason = "NOT_ADMITTED"
        elif can_dm is None:
            a.excluded_reason = "DM_UNVERIFIED"
        elif can_dm is False:
            a.excluded_reason = "DM_UNAVAILABLE"
        else:
            a.delivery_eligible = True
        return a

    def _build_assignments(self, t: Task, sources) -> tuple[list[Assignment], str]:
        """Назначения карточки + код слияния источников (0.2.1 §5).

        Стикер «Ответственный» — явные соисполнители; нативные назначения
        дополняют его, но не обязаны совпадать с каждым именем. Каждый
        подтверждённый человек получает независимое назначение; нераспознанные
        имена и UUID сохраняются в диагностике и не мешают остальным.
        """
        from .assignments import Member, resolve

        members: list[Member] = []
        for tid, view in self._member_views.items():
            state = view.membership_state
            admitted = bool(
                is_admitted(view.as_admission_member(), self.admin_id)
                and state is MembershipState.ACTIVE
            )
            can_dm = view.can_dm is True
            aliases = tuple(dict.fromkeys(n for n in (view.names or ()) if n))
            if view.display_name and view.display_name not in aliases:
                aliases = (view.display_name, *aliases)
            members.append(Member(tid, aliases, admitted, can_dm))
        sticker_raw = t.stickers.get(STICKER_ASSIGNEE)
        sticker = sticker_raw if sticker_raw and sticker_raw.strip() else None
        native_ids = tuple(uid for uid in t.assignee_user_ids if uid)
        user_map = {
            str(k): int(v)
            for k, v in self.resolver.yougile_user_map.items()
            if isinstance(v, int) and not isinstance(v, bool)
        }
        res = resolve(sticker, native_ids, members, user_map)
        code = res.code
        source_kind = "sticker" if sticker else "native"
        if code == "CONFLICTING_ASSIGNMENT":
            unresolved = tuple(
                sorted(
                    {
                        *(f"yougile:{uid}" for uid in res.unmapped_native),
                        *res.unresolved_names,
                    }
                )
            )
            a = Assignment(
                raw_source=sticker_raw,
                source_kind="merged",
                identity_status="conflict",
                identity=IdentitySet(
                    ids=frozenset(),
                    unresolved=unresolved,
                    present=True,
                    complete=False,
                ),
                admitted=None,
                can_dm=None,
                excluded_reason="CONFLICTING_ASSIGNMENT",
            )
            return [a], code

        assignments: list[Assignment] = []
        extra = tuple(res.unresolved_names) + tuple(
            f"yougile:{uid}" for uid in res.unmapped_native
        )
        for tg_id in res.confirmed:
            assignments.append(
                self._assignment_for_id(
                    tg_id,
                    source_kind=source_kind,
                    raw_source=sticker_raw if sticker else None,
                    extra_unresolved=extra,
                )
            )
        for name in res.unresolved_names:
            assignments.append(
                Assignment(
                    raw_source=name,
                    source_kind="sticker",
                    identity_status="unresolved",
                    identity=IdentitySet(unresolved=(name,), present=True, complete=False),
                    excluded_reason="UNRESOLVED",
                )
            )
        # Нативные UUID вне подтверждённого множества стикера не получают
        # поручение (могут соответствовать нераспознанному имени), но остаются
        # диагностируемой неполнотой, а не конфликтом.
        if not sticker:
            for uid in res.unmapped_native:
                assignments.append(
                    Assignment(
                        raw_source=f"yougile:{uid}",
                        source_kind="native",
                        identity_status="unresolved",
                        identity=IdentitySet(
                            unresolved=(f"yougile:{uid}",), present=True, complete=False
                        ),
                        excluded_reason="UNRESOLVED",
                    )
                )
        elif res.unmapped_native and res.confirmed:
            # уже учтены в extra_unresolved у подтверждённых назначений;
            # отдельного назначения-получателя нет
            pass
        if not assignments and code in ("UNRESOLVED", "UNASSIGNED"):
            assignments.append(
                Assignment(
                    raw_source=sticker_raw,
                    source_kind="merged",
                    identity_status="unresolved",
                    identity=IdentitySet(
                        unresolved=tuple(sorted({*res.unresolved_names, *res.unmapped_native})),
                        present=bool(sticker or native_ids or t.raw is not None),
                        complete=code == "UNASSIGNED",
                    ),
                    admitted=None,
                    can_dm=None,
                    excluded_reason=None if code == "UNASSIGNED" else "UNRESOLVED",
                )
            )
        return assignments, code

    # ==== План (Q5 §E) ====

    def build_plan(
        self,
        tasks: list[Task],
        *,
        cycle_id: str,
        meeting_date: str | None = None,
        collected_at: str | None = None,
        snapshot_checksum: str | None = None,
        roster_version: str | None = None,
        page_complete: bool | None = None,
    ) -> tuple[SurveyPlan, SelectionResult]:
        sel = self.selector.select(tasks)
        plan = SurveyPlan(
            cycle_id=cycle_id,
            meeting_date=meeting_date,
            collected_at=collected_at,
            snapshot_checksum=snapshot_checksum,
            roster_version=roster_version,
            status="partial" if page_complete is False else "complete",
            selection_rows=list(sel.rows),
        )
        for t in sel.selected:
            refs, sources = collect_assignees_compat(t, self.resolver)
            assignments, code = self._build_assignments(t, sources)
            if code == "CONFLICTING_ASSIGNMENT":
                sources.conflict = True
                sources.conflict_detail = sources.conflict_detail or (
                    "sticker and assignedUserIds present and DO NOT match"
                )
            row_code = next((r["code"] for r in sel.rows if r["task_uuid"] == t.uuid), None)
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
                assignments=assignments,
                selection_code=row_code,
                merge_code=code,
            )
            plan.items.append(item)
            if not any(a.delivery_eligible for a in assignments):
                # в списке задач, требующих внимания, но без адресата (Q5 §A)
                plan.unmapped_report.append(
                    {
                        "task_uuid": t.uuid,
                        "public_id": t.public_id,
                        "title": t.title,
                        "merge_code": code,
                        "reasons": sorted(
                            {a.excluded_reason for a in assignments if a.excluded_reason}
                        ),
                    }
                )
        for ex in sel.excluded:
            plan.excluded.append(ex)
        plan.diagnostics = list(sel.diagnostics)
        plan.items.sort(key=_sort_key)
        return plan, sel

    # ==== Черновики сообщений (ТЗ §27.1, Q5 §F) ====

    @staticmethod
    def draft_for_person(person, items: list[SurveyPlanItem], plan: SurveyPlan) -> str:
        """Legacy-черновик (ТЗ §27.1): сохранён для старого контура тестов."""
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

    @staticmethod
    def normative_draft(
        display_name: str, items: list[SurveyPlanItem], meeting_date: str | None
    ) -> str:
        """Черновик нормативного вида (ТЗ Q5 §F) — точный текст.

        Состояние карточки — название колонки; сроки не выдумываются; чужие
        поручения не подмешиваются. Контекст — только дословный при
        необходимости, без LLM-пересказа.
        """
        date_ru = ""
        if meeting_date:
            parts = meeting_date.split("-")
            if len(parts) == 3:
                date_ru = f"{parts[2]}.{parts[1]}.{parts[0]}"
        lines = [f"Опрос по поручениям к собранию {date_ru}".rstrip(), ""]
        n = len(items)
        lines.append(f"{display_name}, у тебя {n} открытых поручений.")
        lines.append("")
        for i, item in enumerate(items, 1):
            pid = item.public_id or item.task_uuid
            lines.append(f"{i}. {item.title} ({pid})")
            lines.append(f"   Состояние в YouGile: {item.column_title or 'неизвестно'}")
            if item.url:
                lines.append(f"   Ссылка: {item.url}")
            else:
                lines.append(f"   Ссылка: {pid} (ссылка не подтверждена)")
            lines.append("")
        lines.append("Отметь актуальное состояние каждого поручения.")
        lines.append("При необходимости оставь комментарий.")
        return "\n".join(lines) + "\n"

    def build_recipient_documents(
        self, plan: SurveyPlan
    ) -> tuple[dict[str, str], dict[int, list[SurveyPlanItem]]]:
        """Файлы recipient-NNN.md + приватная карта индекса (ТЗ Q5 §F).

        Имена файлов без имён/токенов/path traversal: только порядковый номер.
        Недоставляемые документы не создаются: только delivery_eligible.
        """
        ready, _conflicts = ready_groups(plan)
        docs: dict[str, str] = {}
        index: dict[str, int] = {}
        ordered_ids = sorted(ready)
        for no, tg_id in enumerate(ordered_ids, 1):
            items = ready[tg_id]
            view = self._member_views.get(tg_id)
            name = (view.display_name if view else None) or f"recipient-{no:03d}"
            docs[f"recipient-{no:03d}.md"] = self.normative_draft(name, items, plan.meeting_date)
            index[str(tg_id)] = no
        plan.recipient_index = index
        return docs, ready

    def build_drafts(self, plan: SurveyPlan) -> dict[str, str]:
        """Черновики по группам получателей (ТЗ §27.1, legacy-контур).

        Ключ группы — устойчивая идентичность: member_tg_id, затем raw_name.
        Это legacy-группировка по идентичности для совместимости и тестов
        сопоставления; она не является списком адресатов для рассылки.
        Доставляемые черновики и получателей определяет строгий гейт Q5 §E:
        ``ready_groups`` / ``build_recipient_documents`` (Q6 §4.2).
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
        """Только подтверждённые получатели (ТЗ §26.1), ключ — идентичность.

        Право рассылки определяется строгим гейтом Q5 §E: у карточки должно
        быть ``Assignment.delivery_eligible`` для того же tg_user_id, что и
        установленная личность. ``PersonRef.status == RESOLVED`` сам по себе
        допуска не даёт (Q6 §4.2); совместимый старый план без ``assignments``
        достаточного доказательства допуска не содержит и автоматически
        пригодным к рассылке не считается.
        """
        out: dict[str, PersonRef] = {}
        for item in plan.items:
            eligible_ids = {
                a.tg_user_id
                for a in (getattr(item, "assignments", None) or [])
                if a.delivery_eligible and isinstance(a.tg_user_id, int)
            }
            if not eligible_ids:
                continue
            for person in item.assignees:
                if person.status is not RecipientStatus.RESOLVED:
                    continue
                if person.member_tg_id not in eligible_ids:
                    continue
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


def collect_assignees_compat(t: Task, resolver: IdentityResolver):
    """Сбор PersonRef (legacy-совместимость) + источников назначения.

    Автор и «Кто поднял вопрос?» не используются (ТЗ §25.3 п.7–8).
    """
    src = resolver.resolve_task(t)
    refs: list[PersonRef] = []
    seen: set[str] = set()
    for name in src.sticker_names:
        key = normalize_name(name)
        if key in seen:
            continue
        seen.add(key)
        refs.append(resolver.resolve(name))
    for uid in src.assigned_user_ids:
        tid = resolver.yougile_user_map.get(uid)
        if tid is not None:
            m = next((x for x in resolver.roster if getattr(x, "tg_user_id", None) == tid), None)
            # статус личности — по тем же правилам членства, что resolve():
            # pending/archived -> NOT_ADMITTED; can_dm в статус не входит
            # (право рассылки определяет гейт Q5 §E, Q6 §4.2)
            state = getattr(m, "membership_state", None) if m is not None else None
            state_val = getattr(state, "value", state)
            status = (
                RecipientStatus.NOT_ADMITTED
                if state_val in ("archived", "pending")
                else RecipientStatus.RESOLVED
            )
            if m is None:
                status = RecipientStatus.UNKNOWN_PERSON
            refs.append(
                PersonRef(
                    raw_name=getattr(m, "display_name", None),
                    member_tg_id=tid,
                    member_display_name=getattr(m, "display_name", None),
                    status=status,
                )
            )
        else:
            refs.append(
                PersonRef(
                    raw_name=None,
                    status=RecipientStatus.UNKNOWN_PERSON,
                    candidates=[f"yougile_user:{uid}"],
                )
            )
    return refs, src


# Ответы исполнителя описываются только действующим enum (ТЗ Q5 §F).
ANSWER_ACTIONS = tuple(s.value for s in AnswerState)
