"""Сборка канонической модели собрания из компонентов (ТЗ §12, §17, §21).

Главный конвейер: границы → разбор шапки → дежурные пункты → кандидаты →
классификация → решения → модель собрания. Детерминирован; не обращается к
сети; повторный запуск на одном снимке даёт идентичный результат.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

from commune_secretary.yougile.config import SourceDiagnostics, YouGileConfig
from commune_secretary.yougile.models import (
    BoardEvent,
    CardCoverage,
    EventType,
    MeetingPage,
    Task,
)

from .classification import SUBSTANTIVE_EVENT_TYPES, ClassifiedCard, Classifier
from .diagnostics import AcceptanceFacts, historical_version_of, reconstruction_completeness
from .duties import parse_duty_blocks
from .header import parse_header
from .models import (
    Completeness,
    DecisionKind,
    MeetingModel,
    Membership,
    ProtocolDoc,
    Question,
    TimeBoundaries,
)
from .reconstruction import Reconstruction, ReconstructionInput
from .rendering import SECTION_ORDER
from .timeline import build_boundaries

CORE_ALGORITHM_VERSION = "0.2.0-alpha1"

# Значимые неопределённости реконструкции (ТЗ Q2 §4.7)
SIGNIFICANT_UNKNOWN_CODES = {
    "MEETING_END_UNKNOWN",
    "MEETING_START_UNKNOWN",
    "BOUNDARY_CONFLICT",
    "MEETING_DURATION_ANOMALY",
    "HISTORY_CHAIN_CONFLICT",
    "HISTORY_COVERAGE_UNKNOWN",
}
# Неполнота получения данных: страницы/истории/метаданные (Q2 §4.7)
COVERAGE_BREAKING_CODES = {
    "TASK_HISTORY_INCOMPLETE",
    "SOURCE_ITEM_UNAVAILABLE",
    "SOURCE_UNAVAILABLE",
    "PREHISTORY_UNAVAILABLE",
    "DECISION_SOURCE_UNAVAILABLE",
}


@dataclass
class BuildInput:
    """Вход сборщика: снимок одного собрания."""

    page: MeetingPage | None = None
    meeting_date: str | None = None  # YYYY-MM-DD; если None — из названия страницы
    board_events: list[BoardEvent] = field(default_factory=list)
    tasks: dict[str, Task] = field(default_factory=dict)
    task_histories: dict[str, list[BoardEvent]] = field(default_factory=dict)
    data_origin: str = "synthetic"
    # Q2 §4.2/§4.7: происхождение снимка и его полнота
    agenda_at_start: dict[str, dict] = field(default_factory=dict)
    agenda_at_start_complete: bool | None = None
    captured_at: datetime | None = None
    coverage_complete: bool = True  # истории/страницы получены полностью
    # Per-card покрытие из контракта CardCoverage (ошибки карточки не
    # превращаются в глобальный флаг неполноты документа)
    card_coverage: dict[str, CardCoverage] = field(default_factory=dict)
    source_complete: bool = True  # страницы/истории/метаданные получены
    snapshot_valid: bool = True  # снимок прошёл проверку целостности
    page_updated_at: datetime | None = None  # для historical_version шапки
    # UUID страниц KB, известных источнику: события этих сущностей — не задачи
    known_page_uuids: set[str] = field(default_factory=set)


@dataclass
class BuildOutput:
    model: MeetingModel | None
    doc: ProtocolDoc | None
    diagnostics: SourceDiagnostics
    classified: list[ClassifiedCard] = field(default_factory=list)
    excluded: list[dict] = field(default_factory=list)  # исключённые кандидаты с причинами
    page_candidates: list[MeetingPage] = field(default_factory=list)
    completeness: Completeness = Completeness.FAILED


def _non_task_entity_code(ev: BoardEvent, known_pages: set[str]) -> str | None:
    """Тип сущности события: KB-страница/документ не является задачей.

    Устанавливается по известному UUID страницы или по явному типу
    сущности в raw_event; отсутствие public_id само по себе не основание.
    """
    raw = ev.raw_event if isinstance(ev.raw_event, dict) else {}
    if ev.task_uuid and ev.task_uuid in known_pages:
        return "KNOWN_KB_PAGE"
    page = raw.get("page")
    if isinstance(page, dict):
        pid = page.get("id") or page.get("pageId") or page.get("uuid")
        if isinstance(pid, str) and pid in known_pages:
            return "KNOWN_KB_PAGE"
    if raw.get("pageId") in known_pages:
        return "KNOWN_KB_PAGE"
    for key in (
        "changedObjectType",
        "objectType",
        "entityType",
        "object_type",
        "changed_object_type",
    ):
        val = raw.get(key)
        if isinstance(val, str) and val.strip().lower() in {
            "page",
            "kb_page",
            "kb-page",
            "knowledge_page",
            "knowledge-page",
            "document",
        }:
            return "SOURCE_ENTITY_PAGE"
    etype = str(raw.get("type") or raw.get("eventType") or "").strip().lower()
    if etype.startswith(("page-", "page_", "kb_", "kb-", "knowledge-")):
        return "SOURCE_ENTITY_PAGE"
    return None


class MeetingBuilder:
    """Собирает MeetingModel из нормализованных данных."""

    def __init__(self, config: YouGileConfig | None = None):
        self.config = config or YouGileConfig()

    def build(self, inp: BuildInput) -> BuildOutput:
        diags = SourceDiagnostics()
        if inp.page is None:
            diags.add("MEETING_PAGE_NOT_FOUND", "meeting page is required", severity="error")
            return BuildOutput(None, None, diags, completeness=Completeness.FAILED)

        meeting_date = inp.meeting_date or _date_from_page(inp.page)
        if not meeting_date:
            diags.add(
                "MEETING_PAGE_NOT_FOUND",
                "meeting date not determinable from page title; pass meeting_date explicitly",
                severity="error",
            )
            return BuildOutput(None, None, diags, completeness=Completeness.FAILED)
        mdate = _to_date(meeting_date)

        # --- нетасковые сущности (KB-страницы) исключаются до реконструкции ---
        known_pages = set(inp.known_page_uuids or set())
        non_task_uuids: set[str] = set()
        non_task_excluded: list[dict] = []
        filtered_events: list[BoardEvent] = []
        for ev in inp.board_events:
            code = _non_task_entity_code(ev, known_pages)
            if code is None:
                filtered_events.append(ev)
                continue
            if ev.task_uuid:
                non_task_uuids.add(ev.task_uuid)
            nr = ev.raw_event if isinstance(ev.raw_event, dict) else {}
            pid = nr.get("publicId") or nr.get("title")
            non_task_excluded.append(
                {
                    "task_uuid": ev.task_uuid,
                    "public_id": pid if isinstance(pid, str) else None,
                    "title": None,
                    "exists_in_snapshot": False,
                    "membership": "diagnostic_only",
                    "reasons": ["NON_TASK_ENTITY"],
                    "diagnostics": [code],
                }
            )
            diags.add(
                "NON_TASK_ENTITY_EXCLUDED",
                code,
                entity="event",
                entity_id=ev.task_uuid or ev.event_id,
            )
        if non_task_uuids:
            filtered_events = [e for e in filtered_events if e.task_uuid not in non_task_uuids]
        inp = BuildInput(
            page=inp.page,
            meeting_date=inp.meeting_date,
            board_events=filtered_events,
            tasks={k: v for k, v in inp.tasks.items() if k not in non_task_uuids},
            task_histories={k: v for k, v in inp.task_histories.items() if k not in non_task_uuids},
            data_origin=inp.data_origin,
            agenda_at_start={
                k: v for k, v in inp.agenda_at_start.items() if k not in non_task_uuids
            },
            agenda_at_start_complete=inp.agenda_at_start_complete,
            captured_at=inp.captured_at,
            coverage_complete=inp.coverage_complete,
            card_coverage={
                k: v for k, v in inp.card_coverage.items() if k not in non_task_uuids
            },
            source_complete=inp.source_complete,
            snapshot_valid=inp.snapshot_valid,
            page_updated_at=inp.page_updated_at,
            known_page_uuids=inp.known_page_uuids,
        )

        # --- шапка ---
        header, remaining = parse_header(inp.page.content_markdown or "")
        if header.meeting_date is None:
            header.meeting_date = meeting_date
        header_conflicts = list(header.conflicts)
        for c in header_conflicts:
            diags.add("MEETING_HEADER_CONFLICT", c, entity="header")

        # --- границы времени ---
        end_recorded = header.end_time is not None
        boundaries = build_boundaries(
            meeting_date, header.start_time, header.end_time, end_recorded=end_recorded
        )
        for a in boundaries.anomalies:
            code = a.split(":")[0]
            diags.add(code, a, entity="time_boundaries")

        # --- дежурные пункты ---
        duties = parse_duty_blocks(remaining)

        # --- реконструкция ---
        recon = Reconstruction(
            ReconstructionInput(
                meeting_date=meeting_date,
                start=boundaries.start,
                end=boundaries.end,
                collection_boundary=boundaries.collection_boundary,
                board_events=inp.board_events,
                tasks=inp.tasks,
                task_histories=inp.task_histories,
                agenda_at_start=inp.agenda_at_start,
                agenda_at_start_complete=inp.agenda_at_start_complete,
                captured_at=inp.captured_at,
                coverage_complete=inp.coverage_complete,
                card_coverage=inp.card_coverage,
            ),
            self.config,
        )
        candidates = recon.candidate_uuids()
        for code in recon.diagnostics:
            diags.add(code.split(":")[0], code, entity="reconstruction")
        classifier = Classifier(recon)

        questions: list[Question] = []
        classified_all: list[ClassifiedCard] = []
        excluded: list[dict] = []
        meeting_end_date = boundaries.end.date() if boundaries.end is not None else None

        for uid, reasons in candidates.items():
            card = recon.card_for(uid)
            if card is None:  # pragma: no cover - card_for больше не возвращает None
                continue
            tl = recon.timeline_for(uid)
            cc = classifier.classify(card, tl, reasons, inp.task_histories)
            # per-card покрытие: ошибка конкретной карточки диагностируется
            # у неё и не блокирует остальные карточки
            for err in recon.coverage_errors(uid):
                if err not in cc.diagnostics:
                    cc.diagnostics.append(err)
                diags.add(err, f"{uid}: per-card coverage error {err}", entity="task", entity_id=uid)
            classified_all.append(cc)
            for note in tl.reconstruction_notes:
                note_code = note.split(":")[0].strip()
                if note_code in COVERAGE_BREAKING_CODES or note_code in {
                    "HISTORY_CHAIN_CONFLICT",
                    "HISTORY_COVERAGE_UNKNOWN",
                }:
                    diags.add(note_code, f"{uid}: {note}", entity="task", entity_id=uid)

            if cc.section is None:
                # неоднозначные не исчезают: остаются в отчёте (ТЗ §18.6, Q2 §4.2)
                excluded.append(
                    {
                        "task_uuid": uid,
                        "public_id": card.public_id,
                        "title": card.title,
                        "exists_in_snapshot": card.exists_now,
                        "membership": cc.membership.value,
                        "reasons": cc.membership_reasons,
                        "diagnostics": cc.diagnostics,
                        "classification": cc.classification_reasons,
                    }
                )
            if cc.membership.value == "excluded":
                # исключённые — только в реестре исключений (ТЗ §4.4);
                # карточка без раздела остаётся в модели: рендер показывает её
                # в «Категория не подтверждена» / «Не удалось подтвердить
                # принадлежность» (ТЗ §18.6, L734), полнота не притворяется полной
                continue

            # --- решения (ТЗ §19, Q2 §5.2) ---
            created_during = any(
                ev.event_type is EventType.TASK_CREATED and recon._during_meeting(ev.timestamp)
                for ev in tl.all_events_during
            )
            changed_in_window = any(
                ev.event_type is EventType.TASK_DESCRIPTION_CHANGED
                and recon._during_meeting(ev.timestamp)
                for ev in tl.all_events_during
            )
            hist_available = _history_version_signal(inp.task_histories.get(uid, []))
            dec = _extract_decisions(
                card.description,
                mdate,
                uid,
                card.public_id,
                created_during,
                hist_available,
                changed_in_window,
                meeting_end_date,
                related_to_meeting=cc.membership is Membership.CONFIRMED,
            )
            if card.description is None and recon.card_source_unavailable(
                uid,
                "description_unavailable",
                "card_unavailable",
                "card_response_invalid",
                "card_scope_mismatch",
                "card_id_mismatch",
            ):
                dec.kind = DecisionKind.SOURCE_UNAVAILABLE
                cc.diagnostics.append("DECISION_SOURCE_UNAVAILABLE")
                diags.add(
                    "DECISION_SOURCE_UNAVAILABLE",
                    f"{uid}: description/source unavailable for card",
                    entity="task",
                    entity_id=uid,
                )
            for code in dec.diagnostics:
                diags.add(code.split(":")[0], code, entity="task", entity_id=uid)

            q = Question(
                card=card,
                section=cc.section,
                origin=cc.origin,
                membership=cc.membership,
                disposition=cc.disposition,
                membership_reasons=cc.membership_reasons,
                classification_reasons=cc.classification_reasons,
                reason_code=cc.reason_code,
                evidence_refs=list(cc.evidence_refs),
                carried_note=cc.carried_note,
                decisions=dec.decisions,
                decision_kind=dec.kind,
                diagnostics=list(cc.diagnostics),
            )
            questions.append(q)

        # --- порядок вопросов (ТЗ §18.8, Q2 §4.6): разделы каноном протокола
        # §21 (старые → перенесённые → новые); внутри — первый существенный
        # технический порядок в окне; agenda_only — стабильный публичный ID
        # с натуральной сортировкой («-9» перед «-10»), UUID tie-breaker.
        for q in questions:
            q.order_key = _order_key(q, inp.task_histories, recon)
        section_rank = {s.value: i for i, s in enumerate(SECTION_ORDER)}
        questions.sort(
            key=lambda q: (
                section_rank.get(q.section.value, len(section_rank))
                if q.section
                else len(section_rank),
                q.order_key,
            )
        )

        # --- полнота (ТЗ §21.4, Q2 §4.7) ---
        completeness, source_complete, hist_version = _assess_completeness(diags, boundaries, inp)

        model = MeetingModel(
            page_uuid=inp.page.page_uuid,
            meeting_date=meeting_date,
            header=header,
            duties=duties,
            questions=questions,
            boundaries=boundaries,
            completeness=completeness,
            data_origin=inp.data_origin,
            ambiguities=diags.codes(),
            reconstruction_limits=_limits(boundaries),
            source_complete=source_complete,
            historical_version=hist_version,
        )
        doc = ProtocolDoc(meeting=model, generated_from_version=CORE_ALGORITHM_VERSION)
        return BuildOutput(
            model,
            doc,
            diags,
            classified_all,
            non_task_excluded + excluded,
            completeness=completeness,
        )


def _date_from_page(page: MeetingPage) -> str | None:
    from .header import parse_meeting_date_from_title

    return parse_meeting_date_from_title(page.title)


def _to_date(s: str) -> date:
    y, m, d = (int(x) for x in s.split("-"))
    return date(y, m, d)


def _history_version_signal(history: list[BoardEvent]) -> bool | None:
    """Доступна ли историческая версия описания на cutoff (ТЗ §19.5).

    Наличие события правки (history) НЕ доказывает конкретный текст версии
    на границе сбора: источник не отдаёт снимок версии. Возвращаем None,
    чтобы не утверждать «current_version»/«историческая версия доказана».
    """
    return None


def _extract_decisions(
    description: str | None,
    mdate: date,
    uid: str,
    public_id: str | None,
    created_during: bool,
    hist_available: bool | None,
    changed_in_window: bool = False,
    meeting_end_date: date | None = None,
    related_to_meeting: bool = False,
):
    from .decisions import extract_from_description

    return extract_from_description(
        description,
        meeting_date=mdate,
        task_uuid=uid,
        task_public_id=public_id,
        created_during_meeting=created_during,
        historical_version_available=hist_available,
        changed_in_window=changed_in_window,
        meeting_end_date=meeting_end_date,
        related_to_meeting=related_to_meeting,
    )


def _natural_pid_key(pid: str | None) -> tuple:
    """Натуральный ключ публичного ID: «-9» перед «-10» (ТЗ Q2 §4.6)."""
    parts = [p for p in re.split(r"(\d+)", pid or "") if p != ""]
    return tuple((1, int(p)) if p.isdigit() else (0, p) for p in parts)


def _order_key(
    q: Question,
    histories: dict[str, list[BoardEvent]],
    recon: Reconstruction,
) -> tuple:
    """ТЗ Q2 §4.6: подтверждённая историческая позиция на начало, если источник
    даёт; иначе первое существенное действие в окне (технический порядок);
    agenda_only — стабильный публичный ID (натуральная сортировка,
    UUID tie-breaker). Не по словарю, участнику или текущему положению.
    """
    pid_key = _natural_pid_key(q.card.public_id)
    uuid_key = q.card.task_uuid
    if q.membership.value == "agenda_only":
        # позиция на начало событиями окна не доказывается; публичный ID
        return (float("inf"), pid_key, uuid_key)
    first_action = None
    for ev in sorted(histories.get(q.card.task_uuid, []), key=lambda e: e.sort_key()):
        if (
            ev.event_type in SUBSTANTIVE_EVENT_TYPES
            and ev.timestamp is not None
            and recon._during_meeting(ev.timestamp)
        ):
            first_action = ev.timestamp
            break
    if first_action is None:
        first_action = q.card.created_at
    ts_key = first_action.timestamp() if first_action else float("inf")
    return (ts_key, pid_key, uuid_key)


def _assess_completeness(
    diags: SourceDiagnostics, boundaries: TimeBoundaries, inp: BuildInput
) -> tuple[Completeness, bool, str]:
    """Три независимые характеристики полноты (ТЗ Q2 §4.7).

    reconstruction_completeness — по нормативному коду AcceptanceFacts;
    source_complete — получены ли страницы/истории/метаданные
    (board_events_complete — свойство одного запроса, не всего протокола,
    поэтому tasks_incomplete игнорировать нельзя);
    historical_version — as_of_verified|current_version|unknown для шапки.
    """
    hist_version = historical_version_of(inp.page_updated_at, boundaries.collection_boundary)
    codes = set(diags.codes())
    if inp.card_coverage:
        # Неполнота — по per-card покрытию из контракта CardCoverage, а не
        # глобальным флагом. Ошибка одной карточки не обнуляет данные других,
        # но честно делает документ неполным по этой карточке.
        per_card_ok = all(
            cov.card_fetched
            and cov.history_fetched
            and cov.interval_covered
            and not cov.errors
            for cov in inp.card_coverage.values()
        )
        if not inp.card_coverage:
            per_card_ok = False
        coverage = (
            inp.source_complete
            and inp.agenda_at_start_complete is not False
            and per_card_ok
        )
    else:
        coverage = (
            inp.source_complete
            and inp.coverage_complete
            and inp.agenda_at_start_complete is not False
            and not (codes & COVERAGE_BREAKING_CODES)
        )
    facts = AcceptanceFacts(
        valid_snapshot=inp.snapshot_valid,
        unique_page=True,  # сборщик получает ровно одну страницу собрания
        has_meaningful_draft=True,  # модель построена из полученных данных
        required_coverage_complete=coverage,
        historical_header_verified=(hist_version == "as_of_verified"),
        boundaries_verified=(
            boundaries.start is not None
            and boundaries.end is not None
            and not (codes & {"BOUNDARY_CONFLICT"})
        ),
        significant_unknowns=bool(codes & SIGNIFICANT_UNKNOWN_CODES),
    )
    return reconstruction_completeness(facts), coverage, hist_version


def _limits(boundaries: TimeBoundaries) -> list[str]:
    limits: list[str] = []
    if boundaries.end is None:
        limits.append("end unknown: interval bounded by technical collection boundary (06:00 MSK)")
    if boundaries.start is None:
        limits.append("start unknown: before-state not reconstructed")
    return limits
