# Q6 review fixes: one test per corrected defect (ТЗ §8.2), anonymous fixtures.
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from commune_secretary.clock import tz_of
from commune_secretary.meeting.models import Completeness, Membership, QuestionOrigin
from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.meeting.rendering import _completeness_footer, render_markdown
from commune_secretary.yougile.config import COL_NEW_QUESTIONS
from commune_secretary.yougile.models import MeetingPage, Task

_MSK = tz_of()
_PAGE = MeetingPage(
    page_uuid="p",
    title="Собрание 12.11.2024",
    content_markdown=(
        "Ведущий собрания: Вед\nПрисутствуют: Участ\nНачало собрания: 19:00\nКонец собрания: 21:00\n"
    ),
    updated_at=datetime(2024, 11, 13, 5, 0, tzinfo=_MSK),
)


def _card(uid: str, pid: str) -> Task:
    return Task(
        uuid=uid,
        public_id=pid,
        title=f"Вопрос {pid}",
        column_id=COL_NEW_QUESTIONS,
        created_at=datetime(2024, 11, 1, tzinfo=_MSK),
    )


def _build(tasks, histories, *, coverage_complete=True, source_complete=True):
    return MeetingBuilder().build(
        BuildInput(
            page=_PAGE,
            meeting_date="2024-11-12",
            board_events=[],
            tasks=tasks,
            task_histories=histories,
            agenda_at_start={uid: {"column": COL_NEW_QUESTIONS} for uid in tasks},
            agenda_at_start_complete=True,
            source_complete=source_complete,
            coverage_complete=coverage_complete,
            captured_at=datetime(2024, 11, 13, 5, 30, tzinfo=_MSK),
            page_updated_at=_PAGE.updated_at,
        )
    )


def _diagnostic_codes(out) -> set[str]:
    entries = getattr(out.diagnostics, "entries", out.diagnostics)
    return {
        getattr(e, "code", None) or (e.get("code") if isinstance(e, dict) else str(e))
        for e in entries
    }


# --- F2: карточка с неподтверждённым происхождением не исчезает из протокола ----


def test_unproven_origin_card_stays_visible_in_unconfirmed_category() -> None:
    """Неполная история: происхождение не доказано — карточка остаётся видимой в
    «Категория не подтверждена» и в реестре, а не молча выпадает (ТЗ §18.6)."""
    card = _card("t-unproven", "RNDM-7")
    out = _build({"t-unproven": card}, {}, coverage_complete=False)
    q = out.model.question_by_uuid("t-unproven")
    assert q is not None
    assert q.origin is QuestionOrigin.UNKNOWN
    assert q.section is None
    assert any(e.get("task_uuid") == "t-unproven" for e in out.excluded)
    text = render_markdown(out.doc)
    assert "Категория не подтверждена" in text
    assert "Вопрос RNDM-7" in text


def test_empty_history_with_full_coverage_is_not_reported_as_incomplete() -> None:
    """Полный источник + пустая история = доказанное отсутствие событий, а не
    неполнота: TASK_HISTORY_INCOMPLETE не появляется (ТЗ §18.5 п.3)."""
    out = _build({"t-empty": _card("t-empty", "RNDM-8")}, {"t-empty": []})
    assert "TASK_HISTORY_INCOMPLETE" not in _diagnostic_codes(out)


def test_incomplete_history_lowers_completeness_and_names_the_limit() -> None:
    """Неполная история роняет полноту до partial, и ограничение названо в футере."""
    out = _build(
        {"t-partial": _card("t-partial", "RNDM-9")}, {"t-partial": []}, coverage_complete=False
    )
    assert out.model.completeness is Completeness.PARTIAL
    assert _completeness_footer(out.model) != ""


# --- F3: «Нет зафиксированных вопросов» только при доказанно полном отборе ----


def test_no_recorded_questions_line_requires_complete_selection() -> None:
    """Если кандидат исключён как недоказуемый, документ не утверждает, что
    зафиксированных вопросов нет (ТЗ L734)."""
    card = _card("t-dropped", "RNDM-10")
    out = _build({"t-dropped": card}, {}, coverage_complete=False)
    assert out.model.completeness is Completeness.PARTIAL
    assert out.doc is not None
    text = render_markdown(out.doc)
    assert "Нет зафиксированных вопросов" not in text
    # одна из двух формулировок неполноты, разрешённых L734
    assert (
        "Не удалось подтвердить вопросы раздела" in text
        or "Зафиксированных вопросов в доступных данных нет" in text
    )
    assert "Категория не подтверждена" in text  # неоднозначные не исчезают
    assert "Вопрос RNDM-10" in text


def test_complete_source_with_genuinely_no_questions_stays_complete() -> None:
    """Контроль: полный источник и действительно пустая повестка — complete, и
    строка «Нет зафиксированных вопросов» допустима."""
    out = MeetingBuilder().build(
        BuildInput(
            page=_PAGE,
            meeting_date="2024-11-12",
            board_events=[],
            tasks={},
            task_histories={},
            agenda_at_start={},
            agenda_at_start_complete=True,
            source_complete=True,
            coverage_complete=True,
            captured_at=datetime(2024, 11, 13, 5, 30, tzinfo=_MSK),
            page_updated_at=_PAGE.updated_at,
        )
    )
    assert out.model.completeness is Completeness.COMPLETE
    assert "Нет зафиксированных вопросов" in render_markdown(out.doc)


def test_agenda_only_card_without_events_is_new_and_visible() -> None:
    """Карточка была в повестке на начало собрания, событий нет → new + agenda_only
    в подразделе «В повестке без зафиксированной обработки» (L419–420, L428)."""
    card = _card("t-agenda", "RNDM-11")
    out = _build({"t-agenda": card}, {"t-agenda": []})
    q = out.model.question_by_uuid("t-agenda")
    assert q is not None
    assert q.origin is QuestionOrigin.NEW
    assert q.membership is Membership.AGENDA_ONLY
    text = render_markdown(out.doc)
    assert "В повестке без зафиксированной обработки" in text
    assert "Вопрос RNDM-11" in text


def test_empty_history_with_incomplete_coverage_keeps_origin_unknown() -> None:
    """При неполном покрытии пустая история не доказывает происхождение."""
    card = _card("t-unk", "RNDM-12")
    out = _build({"t-unk": card}, {"t-unk": []}, coverage_complete=False)
    q = out.model.question_by_uuid("t-unk")
    assert q is not None
    assert q.origin is QuestionOrigin.UNKNOWN
    assert out.model.completeness is Completeness.PARTIAL


# --- F4: ноты реконструкции с breaking-кодом попадают в диагностику ------------


def test_reconstruction_note_with_breaking_code_reaches_diagnostics() -> None:
    """TASK_HISTORY_INCOMPLETE создаётся реконструкцией и должен дойти до
    диагностики, где он снижает полноту (а не теряться в notes)."""
    out = _build({"t-note": _card("t-note", "RNDM-13")}, {"t-note": []}, coverage_complete=False)
    assert "TASK_HISTORY_INCOMPLETE" in _diagnostic_codes(out)
    assert out.model.completeness is Completeness.PARTIAL


@pytest.mark.parametrize("coverage", [True, False])
def test_completeness_never_complete_when_source_incomplete(coverage: bool) -> None:
    """Ни при каких обстоятельствах неполный источник не даёт complete."""
    out = _build(
        {"t-x": _card("t-x", "RNDM-14")},
        {"t-x": []},
        coverage_complete=coverage,
        source_complete=False,
    )
    assert out.model.completeness is Completeness.PARTIAL


# ==== F5/F6: детерминизм и полнота истории (ТЗ §31.12 инвариант 6, §16.4) ====

import itertools  # noqa: E402

from commune_secretary.meeting.reconstruction import (  # noqa: E402
    Reconstruction,
    ReconstructionInput,
)
from commune_secretary.yougile.config import COL_DONE, COL_IN_WORK  # noqa: E402
from commune_secretary.yougile.models import BoardEvent, EventType  # noqa: E402

_S = datetime(2024, 11, 12, 19, tzinfo=_MSK)
_E = _S + timedelta(hours=2)
_C = _S + timedelta(hours=8)


def _move(ts, prev, new, uid="t-mv"):
    return BoardEvent(
        event_id=None,
        timestamp=ts,
        event_type=EventType.TASK_MOVED,
        task_uuid=uid,
        previous_column_id=prev,
        new_column_id=new,
    )


def _recon(board, hist, *, column_now=COL_DONE):
    return Reconstruction(
        ReconstructionInput(
            meeting_date="2024-11-12",
            start=_S,
            end=_E,
            collection_boundary=_C,
            board_events=board,
            tasks={"t-mv": Task(uuid="t-mv", column_id=column_now)},
            task_histories={"t-mv": hist},
        )
    )


def test_same_timestamp_moves_are_order_independent() -> None:
    """Два перемещения в один момент: перестановка входа не меняет результат."""
    t = _S + timedelta(minutes=10)
    chain = [
        _move(t, COL_NEW_QUESTIONS, COL_IN_WORK),
        _move(t, COL_IN_WORK, COL_DONE),
    ]
    results = set()
    for perm in itertools.permutations(chain):
        tl = _recon(list(perm), list(perm)).timeline_for("t-mv")
        results.add(tl.column_at_end)
    assert results == {COL_DONE}


def test_same_timestamp_chain_of_three_is_order_independent() -> None:
    t = _S + timedelta(minutes=10)
    chain = [
        _move(t, COL_NEW_QUESTIONS, COL_IN_WORK),
        _move(t, COL_IN_WORK, COL_DONE),
        _move(t, COL_DONE, COL_NEW_QUESTIONS),
    ]
    results = set()
    for perm in itertools.permutations(chain):
        tl = _recon(list(perm), list(perm), column_now=COL_NEW_QUESTIONS).timeline_for("t-mv")
        results.add(tl.column_at_end)
    assert results == {COL_NEW_QUESTIONS}


def test_different_timestamps_follow_chronology_not_input_order() -> None:
    """Разные времена: следует хронологии (самое раннее — первым), не входу."""
    b = [
        _move(_S + timedelta(minutes=20), COL_IN_WORK, COL_DONE),
        _move(_S + timedelta(minutes=10), COL_NEW_QUESTIONS, COL_IN_WORK),
    ]
    tl = _recon(b, []).timeline_for("t-mv")
    assert tl.column_at_end == COL_DONE


def test_column_at_end_uses_full_history_not_board_feed_only() -> None:
    """F6: перемещение, известное только из истории карточки, не теряется."""
    board = [_move(_S + timedelta(minutes=10), COL_NEW_QUESTIONS, COL_IN_WORK)]
    hist = [_move(_S + timedelta(minutes=90), COL_IN_WORK, COL_DONE)]
    tl = _recon(board, hist).timeline_for("t-mv")
    assert tl.column_at_end == COL_DONE
    assert tl.column_at_collection == COL_DONE


def test_column_at_end_excludes_moves_strictly_after_end() -> None:
    """Граница: событие строго после конца собрания не меняет column_at_end."""
    board = [_move(_S + timedelta(minutes=10), COL_NEW_QUESTIONS, COL_IN_WORK)]
    hist = [
        _move(_S + timedelta(minutes=90), COL_IN_WORK, COL_DONE),
        _move(_S + timedelta(minutes=150), COL_DONE, COL_NEW_QUESTIONS),
    ]
    tl = _recon(board, hist, column_now=COL_NEW_QUESTIONS).timeline_for("t-mv")
    assert tl.column_at_end == COL_DONE
    assert tl.column_at_collection == COL_NEW_QUESTIONS


def test_duplicate_transition_from_two_sources_is_one_move() -> None:
    """Один переход из ленты и из истории (разные event_id) — одно перемещение:
    дубликат не читается как возврат в прежнюю колонку (ТЗ §16.4)."""

    def mv(m, frm, to, eid):
        return BoardEvent(
            event_id=eid,
            timestamp=_S + timedelta(minutes=m),
            event_type=EventType.TASK_MOVED,
            task_uuid="t-mv",
            previous_column_id=frm,
            new_column_id=to,
        )

    board = [mv(10, COL_NEW_QUESTIONS, COL_IN_WORK, "b-1")]
    hist = [mv(10, COL_NEW_QUESTIONS, COL_IN_WORK, "h-1"), mv(30, COL_IN_WORK, COL_DONE, "h-2")]
    tl = _recon(board, hist).timeline_for("t-mv")
    assert tl.column_at_end == COL_DONE
    assert tl.column_at_collection == COL_DONE


def test_resolve_same_ts_dedupes_same_transition_and_chains() -> None:
    def mv(eid: str, frm: str, to: str):
        return BoardEvent(
            event_id=eid,
            timestamp=_S,
            event_type=EventType.TASK_MOVED,
            task_uuid="t-mv",
            previous_column_id=frm,
            new_column_id=to,
        )

    pool = [
        mv("late", COL_IN_WORK, COL_DONE),
        mv("dup-a", COL_NEW_QUESTIONS, COL_IN_WORK),
        mv("dup-b", COL_NEW_QUESTIONS, COL_IN_WORK),
    ]
    out = Reconstruction.resolve_same_ts(pool)
    # дубликат перехода удалён; цепочка NEW→IN_WORK→DONE упорядочена логически
    assert [e.event_id for e in out] == ["dup-a", "late"]
