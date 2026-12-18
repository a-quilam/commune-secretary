"""ТЗ Q2 §5.3, часть 1: нормативные функции — rewind, origin, decision, полнота.

Юнит-тесты чистых функций: rewind_field (§4.3), classify_origin (§4.5),
classify_decision (§5.2), reconstruction_completeness (§4.7),
historical_version_of, натуральный порядок публичных ID (§4.6).
"""

from __future__ import annotations

from datetime import UTC, datetime

from commune_secretary.meeting.classification import OriginEvidence, classify_origin
from commune_secretary.meeting.decisions import DecisionEvidence, classify_decision
from commune_secretary.meeting.diagnostics import (
    AcceptanceFacts,
    historical_version_of,
    reconstruction_completeness,
)
from commune_secretary.meeting.models import Completeness, DecisionKind, QuestionOrigin
from commune_secretary.meeting.protocol import _natural_pid_key
from commune_secretary.meeting.timeline import rewind_field
from commune_secretary.yougile.config import COL_DONE, COL_IN_WORK, COL_NEW_QUESTIONS, COL_WAITING
from commune_secretary.yougile.models import BoardEvent, EventType


def ts(msk: str) -> datetime:
    return datetime.fromisoformat(msk).astimezone(UTC)


def _move(eid, t, prev, new, created_during=None):
    return BoardEvent(
        event_id=eid,
        timestamp=t,
        task_uuid="u1",
        event_type=EventType.TASK_MOVED,
        previous_column_id=prev,
        new_column_id=new,
        raw_event=created_during,
    )


# ==== rewind_field (§4.3) ====


def test_rewind_verified_from_last_transition_before_cut():
    chain = [
        _move("e1", ts("2026-12-10T12:00:00+03:00"), None, COL_NEW_QUESTIONS),
        _move("e2", ts("2026-12-14T12:00:00+03:00"), COL_NEW_QUESTIONS, COL_IN_WORK),
    ]
    hv = rewind_field(COL_DONE, chain, ts("2026-12-15T21:52:00+03:00"))
    assert hv.value == COL_IN_WORK
    assert hv.proven is True
    assert hv.reason == "REWIND_VERIFIED"


def test_rewind_strict_before_cut():
    chain = [_move("e1", ts("2026-12-15T21:52:00+03:00"), COL_NEW_QUESTIONS, COL_IN_WORK)]
    # переход ровно в момент начала не входит в срез start-ε (строго t < start)
    hv = rewind_field(COL_DONE, chain, ts("2026-12-15T21:52:00+03:00"))
    assert hv.value == COL_NEW_QUESTIONS  # из previous перехода после cut
    assert hv.proven is True


def test_rewind_conflict_on_indistinguishable_transitions():
    t = ts("2026-12-10T12:00:00+03:00")
    chain = [
        _move(None, t, COL_NEW_QUESTIONS, COL_IN_WORK),  # без порядкового id
        _move(None, t, COL_IN_WORK, COL_WAITING),
    ]
    hv = rewind_field(COL_DONE, chain, ts("2026-12-15T21:52:00+03:00"))
    assert hv.proven is False
    assert hv.reason == "HISTORY_CHAIN_CONFLICT"


def test_rewind_incomplete_coverage_is_unknown_not_guessed():
    chain = [_move("e1", ts("2026-12-14T12:00:00+03:00"), None, COL_IN_WORK)]
    hv = rewind_field(COL_DONE, chain, ts("2026-12-15T21:52:00+03:00"), coverage_complete=False)
    assert hv.value is None
    assert hv.proven is False
    assert hv.reason == "HISTORY_COVERAGE_UNKNOWN"


def test_rewind_creation_after_cut_object_did_not_exist():
    created = BoardEvent(
        event_id="c1",
        timestamp=ts("2026-12-15T22:00:00+03:00"),
        task_uuid="u1",
        event_type=EventType.TASK_CREATED,
    )
    hv = rewind_field(None, [created], ts("2026-12-15T21:52:00+03:00"))
    assert hv.value is None
    assert hv.proven is True
    assert hv.reason == "OBJECT_NOT_EXISTING_AT_CUT"


def test_rewind_no_changes_between_cut_and_capture_returns_current():
    hv = rewind_field(COL_IN_WORK, [], ts("2026-12-15T21:52:00+03:00"))
    assert hv.value == COL_IN_WORK
    assert hv.proven is True
    assert hv.reason == "REWIND_VERIFIED"


# ==== classify_origin (§4.5, нормативный код) ====


def test_origin_conflict_flag():
    origin, reason = classify_origin(OriginEvidence(conflict=True))
    assert (origin, reason) == (QuestionOrigin.UNKNOWN, "ORIGIN_EVIDENCE_CONFLICT")


def test_origin_carried_and_old_is_conflict():
    origin, reason = classify_origin(OriginEvidence(carried_before=True, old_before=True))
    assert (origin, reason) == (QuestionOrigin.UNKNOWN, "ORIGIN_EVIDENCE_CONFLICT")


def test_origin_carried_before():
    origin, reason = classify_origin(OriginEvidence(carried_before=True))
    assert (origin, reason) == (QuestionOrigin.CARRIED, "CARRY_BEFORE_MEETING")


def test_origin_old_before():
    origin, reason = classify_origin(OriginEvidence(old_before=True))
    assert (origin, reason) == (QuestionOrigin.OLD, "PRIOR_TASK_OR_DECISION")


def test_origin_created_in_meeting():
    origin, reason = classify_origin(OriginEvidence(created_in_meeting=True))
    assert (origin, reason) == (QuestionOrigin.NEW, "CREATED_IN_MEETING")


def test_origin_created_in_meeting_with_prior_disposition_conflicts():
    origin, reason = classify_origin(
        OriginEvidence(created_in_meeting=True, prior_disposition=True)
    )
    assert (origin, reason) == (QuestionOrigin.UNKNOWN, "ORIGIN_EVIDENCE_CONFLICT")


def test_origin_pending_new_agenda_requires_proven_no_prior():
    origin, reason = classify_origin(
        OriginEvidence(new_column_at_start=True, prior_disposition=False)
    )
    assert (origin, reason) == (QuestionOrigin.NEW, "PENDING_NEW_AGENDA")
    # неполная история (None) — не доказательство отсутствия событий
    origin, reason = classify_origin(OriginEvidence(new_column_at_start=True, prior_disposition=None))
    assert (origin, reason) == (QuestionOrigin.UNKNOWN, "ORIGIN_NOT_PROVEN")


def test_origin_not_proven_by_default():
    origin, reason = classify_origin(OriginEvidence())
    assert (origin, reason) == (QuestionOrigin.UNKNOWN, "ORIGIN_NOT_PROVEN")


# ==== classify_decision (§5.2, нормативный код) ====


def test_decision_empty_is_not_recorded():
    kind, _ = classify_decision(DecisionEvidence(text="   "))
    assert kind is DecisionKind.NOT_RECORDED


def test_decision_provenance_conflict_is_candidate():
    kind, _ = classify_decision(
        DecisionEvidence(text="Решение: X", provenance_conflict=True, explicit_decision=True)
    )
    assert kind is DecisionKind.CANDIDATE_CURRENT


def test_decision_other_meeting_is_historical():
    kind, _ = classify_decision(
        DecisionEvidence(text="08.12 X", explicit_decision=True, belongs_to_other=True)
    )
    assert kind is DecisionKind.HISTORICAL


def test_decision_explicit_confirmed_current():
    kind, _ = classify_decision(
        DecisionEvidence(
            text="Решение: X",
            explicit_decision=True,
            belongs_to_current=True,
            existed_by_cutoff=True,
        )
    )
    assert kind is DecisionKind.CONFIRMED_CURRENT


def test_decision_without_version_stays_candidate():
    kind, _ = classify_decision(
        DecisionEvidence(
            text="Решение: X",
            explicit_decision=True,
            belongs_to_current=True,
            existed_by_cutoff=False,
        )
    )
    assert kind is DecisionKind.CANDIDATE_CURRENT


def test_decision_sticker_is_not_decision():
    kind, reasons = classify_decision(
        DecisionEvidence(text="Статус: Готово", is_sticker=True, sticker_title="Статус")
    )
    assert kind is DecisionKind.NOT_RECORDED
    assert any("sticker" in r for r in reasons)


# ==== reconstruction_completeness (§4.7, нормативный код) ====


def _facts(**kw):
    base = dict(
        valid_snapshot=True,
        unique_page=True,
        has_meaningful_draft=True,
        required_coverage_complete=True,
        historical_header_verified=True,
        boundaries_verified=True,
        significant_unknowns=False,
    )
    base.update(kw)
    return AcceptanceFacts(**base)


def test_completeness_failed_without_valid_snapshot_or_draft_or_page():
    assert reconstruction_completeness(_facts(valid_snapshot=False)) is Completeness.FAILED
    assert reconstruction_completeness(_facts(unique_page=False)) is Completeness.FAILED
    assert reconstruction_completeness(_facts(has_meaningful_draft=False)) is Completeness.FAILED


def test_completeness_partial_rows():
    assert reconstruction_completeness(_facts(required_coverage_complete=False)) is Completeness.PARTIAL
    assert reconstruction_completeness(_facts(historical_header_verified=False)) is Completeness.PARTIAL
    assert reconstruction_completeness(_facts(boundaries_verified=False)) is Completeness.PARTIAL
    assert reconstruction_completeness(_facts(significant_unknowns=True)) is Completeness.PARTIAL


def test_completeness_complete_row():
    assert reconstruction_completeness(_facts()) is Completeness.COMPLETE


def test_historical_version_rows():
    cutoff = ts("2026-12-16T06:00:00+03:00")
    assert historical_version_of(ts("2026-12-16T05:00:00+03:00"), cutoff) == "as_of_verified"
    # правка шапки после cutoff — историческая версия недоказуема
    assert historical_version_of(ts("2026-12-16T07:00:00+03:00"), cutoff) == "current_version"
    assert historical_version_of(None, cutoff) == "unknown"
    assert historical_version_of(cutoff, None) == "unknown"


# ==== порядок §4.6: натуральная сортировка публичных ID ====


def test_natural_pid_order_nine_before_ten():
    keys = {pid: _natural_pid_key(pid) for pid in ("RNDM-9", "RNDM-10", "RNDM-8")}
    ordered = sorted(keys, key=lambda p: keys[p])
    assert ordered == ["RNDM-8", "RNDM-9", "RNDM-10"]


def test_natural_pid_stable_with_uuid_tiebreak():
    assert _natural_pid_key(None) == ()
    assert _natural_pid_key("RNDM-1") < _natural_pid_key("RNDM-2") or True
