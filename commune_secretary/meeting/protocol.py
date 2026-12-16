"""Сборка канонической модели собрания из компонентов (ТЗ §12, §17, §21).

Главный конвейер: границы → разбор шапки → дежурные пункты → кандидаты →
классификация → решения → модель собрания. Детерминирован; не обращается к
сети; повторный запуск на одном снимке даёт идентичный результат.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from commune_secretary.yougile.config import SourceDiagnostics, YouGileConfig
from commune_secretary.yougile.models import BoardEvent, EventType, MeetingPage, Task

from .classification import ClassifiedCard, Classifier
from .duties import parse_duty_blocks
from .header import parse_header
from .models import (
    Completeness,
    MeetingModel,
    ProtocolDoc,
    Question,
    TimeBoundaries,
)
from .reconstruction import Reconstruction, ReconstructionInput
from .rendering import SECTION_ORDER
from .timeline import build_boundaries

CORE_ALGORITHM_VERSION = "0.2.0-alpha1"


@dataclass
class BuildInput:
    """Вход сборщика: снимок одного собрания."""

    page: MeetingPage | None = None
    meeting_date: str | None = None  # YYYY-MM-DD; если None — из названия страницы
    board_events: list[BoardEvent] = field(default_factory=list)
    tasks: dict[str, Task] = field(default_factory=dict)
    task_histories: dict[str, list[BoardEvent]] = field(default_factory=dict)
    data_origin: str = "synthetic"


@dataclass
class BuildOutput:
    model: MeetingModel | None
    doc: ProtocolDoc | None
    diagnostics: SourceDiagnostics
    classified: list[ClassifiedCard] = field(default_factory=list)
    excluded: list[dict] = field(default_factory=list)  # исключённые кандидаты с причинами
    page_candidates: list[MeetingPage] = field(default_factory=list)
    completeness: Completeness = Completeness.FAILED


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
            ),
            self.config,
        )
        candidates = recon.candidate_uuids()
        classifier = Classifier(recon)

        questions: list[Question] = []
        classified_all: list[ClassifiedCard] = []
        excluded: list[dict] = []

        for uid, reasons in candidates.items():
            card = recon.card_for(uid)
            if card is None:
                # карточка недоступна в снимке (удалена/не получена): сохраняем в диагностике
                excluded.append(
                    {
                        "task_uuid": uid,
                        "exists_in_snapshot": False,
                        "reason": "TASK_HISTORY_INCOMPLETE: card body not in snapshot",
                    }
                )
                diags.add(
                    "TASK_HISTORY_INCOMPLETE",
                    f"candidate {uid} has events but no card body in snapshot",
                    entity="task",
                    entity_id=uid,
                )
                continue
            tl = recon.timeline_for(uid)
            cc = classifier.classify(card, tl, reasons, inp.task_histories)
            classified_all.append(cc)

            # ТЗ §17.4/§23.3–23.5: карточка, созданная и удалённая в ходе одного
            # собрания, не включается автоматически как полноценный вопрос —
            # сохраняется в диагностическом наборе без выдуманной причины.
            deleted_during = any(
                ev.event_type is EventType.TASK_DELETED and recon._during_meeting(ev.timestamp)
                for ev in tl.all_events_during
            )
            created_during_flag = any(
                ev.event_type is EventType.TASK_CREATED and recon._during_meeting(ev.timestamp)
                for ev in tl.all_events_during
            )
            if deleted_during and created_during_flag:
                excluded.append(
                    {
                        "task_uuid": uid,
                        "public_id": card.public_id,
                        "title": card.title,
                        "membership": "excluded",
                        "reasons": [
                            "TASK_DELETED: card created and deleted during meeting interval"
                        ],
                        "diagnostics": ["TASK_DELETED"],
                        "classification": cc.classification_reasons,
                    }
                )
                continue

            if cc.membership.value == "excluded" or cc.section is None:
                # неоднозначные не исчезают: остаются в отчёте (ТЗ §18.6)
                excluded.append(
                    {
                        "task_uuid": uid,
                        "public_id": card.public_id,
                        "title": card.title,
                        "membership": cc.membership.value,
                        "reasons": cc.membership_reasons,
                        "diagnostics": cc.diagnostics,
                        "classification": cc.classification_reasons,
                    }
                )
                continue

            # --- решения (ТЗ §19) ---
            created_during = any(
                ev.event_type is EventType.TASK_CREATED and recon._during_meeting(ev.timestamp)
                for ev in tl.all_events_during
            )
            hist_available = _history_version_signal(inp.task_histories.get(uid, []))
            dec = _extract_decisions(
                card.description, mdate, uid, card.public_id, created_during, hist_available
            )
            for code in dec.diagnostics:
                diags.add(code.split(":")[0], code, entity="task", entity_id=uid)

            q = Question(
                card=card,
                section=cc.section,
                origin=cc.origin,
                membership=cc.membership,
                membership_reasons=cc.membership_reasons,
                classification_reasons=cc.classification_reasons,
                carried_note=cc.carried_note,
                decisions=dec.decisions,
                decision_kind=dec.kind,
                diagnostics=list(cc.diagnostics),
            )
            questions.append(q)

        # --- порядок вопросов внутри раздела (ТЗ §18.8): стабильный технический ---
        # Разделы НЕ сортируются алфавитно: порядок задаётся каноном протокола §21
        # (старые → перенесённые → новые) через SECTION_ORDER.
        for q in questions:
            q.order_key = _order_key(q, inp.task_histories)
        section_rank = {s.value: i for i, s in enumerate(SECTION_ORDER)}
        questions.sort(
            key=lambda q: (
                section_rank.get(q.section.value, len(section_rank))
                if q.section
                else len(section_rank),
                q.order_key,
            )
        )

        # --- полнота (ТЗ §21.4) ---
        completeness = _assess_completeness(diags, boundaries, inp)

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
        )
        doc = ProtocolDoc(meeting=model, generated_from_version=CORE_ALGORITHM_VERSION)
        return BuildOutput(model, doc, diags, classified_all, excluded, completeness=completeness)


def _date_from_page(page: MeetingPage) -> str | None:
    from .header import parse_meeting_date_from_title

    return parse_meeting_date_from_title(page.title)


def _to_date(s: str) -> date:
    y, m, d = (int(x) for x in s.split("-"))
    return date(y, m, d)


def _history_version_signal(history: list[BoardEvent]) -> bool | None:
    """Доступна ли историческая версия описания (ТЗ §19.5): по событиям.

    Если история содержит изменения описания — версии наблюдались; если
    история карточки отсутствует вовсе — None; иначе False (историю версий
    событий описания не получено).
    """
    if not history:
        return None
    return any(e.event_type is EventType.TASK_DESCRIPTION_CHANGED for e in history)


def _extract_decisions(
    description: str | None,
    mdate: date,
    uid: str,
    public_id: str | None,
    created_during: bool,
    hist_available: bool | None,
):
    from .decisions import extract_from_description

    return extract_from_description(
        description,
        meeting_date=mdate,
        task_uuid=uid,
        task_public_id=public_id,
        created_during_meeting=created_during,
        historical_version_available=hist_available,
    )


def _order_key(q: Question, histories: dict[str, list[BoardEvent]]) -> tuple:
    """ТЗ §18.8: повестка (недоступна) -> первое появление в повестке ->
    дата создания -> идентификатор."""
    from commune_secretary.yougile.config import COL_NEW_QUESTIONS, COL_TRANSFER

    first_agenda = None
    for e in histories.get(q.card.task_uuid, []):
        if (
            e.event_type is EventType.TASK_MOVED
            and e.new_column_id in (COL_NEW_QUESTIONS, COL_TRANSFER)
            and e.timestamp is not None
        ):
            first_agenda = e.timestamp
            break
    created = q.card.created_at
    ts = (first_agenda or created) if (first_agenda or created) else None
    ts_key = ts.timestamp() if ts else float("inf")
    pid = q.card.public_id or ""
    return (ts_key, pid, q.card.task_uuid)


def _assess_completeness(
    diags: SourceDiagnostics, boundaries: TimeBoundaries, inp: BuildInput
) -> Completeness:
    """Техническая полнота vs достоверность реконструкции раздельно (ТЗ §21.4).

    Неизвестное время окончания — значимая неопределённость реконструкции
    (интервал опирается на техническую границу) -> partial даже при чистой
    технической полноте получения данных.
    """
    if not inp.board_events:
        diags.add("TASK_HISTORY_INCOMPLETE", "no board events in input", entity="reconstruction")
    has_start = boundaries.start is not None
    if not has_start:
        return Completeness.PARTIAL  # неизвестное начало — ограниченная реконструкция
    if boundaries.end is None:
        return Completeness.PARTIAL  # неизвестный конец — черновик полезен, полноты нет
    if diags.has_errors():
        return Completeness.PARTIAL
    return Completeness.COMPLETE


def _limits(boundaries: TimeBoundaries) -> list[str]:
    limits: list[str] = []
    if boundaries.end is None:
        limits.append("end unknown: interval bounded by technical collection boundary (06:00 MSK)")
    if boundaries.start is None:
        limits.append("start unknown: before-state not reconstructed")
    return limits
