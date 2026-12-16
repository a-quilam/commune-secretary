"""Тесты календаря и временных границ (ТЗ §31.4)."""

from __future__ import annotations

from datetime import datetime

from commune_secretary.meeting.timeline import (
    build_boundaries,
    collection_boundary_for,
    find_meeting_page,
    previous_tuesday,
)
from commune_secretary.yougile.models import MeetingPage


def _msk(y, m, d, hh=0, mm=0):
    from commune_secretary.clock import msk

    return msk(y, m, d, hh, mm)


def test_previous_tuesday_on_wednesday():
    # среда 16.12.2026 -> прошедший вторник 15.12
    assert previous_tuesday(_msk(2026, 12, 16)).date().isoformat() == "2026-12-15"


def test_previous_tuesday_on_tuesday():
    assert previous_tuesday(_msk(2026, 12, 15)).date().isoformat() == "2026-12-15"


def test_previous_tuesday_after_midnight_crossover_meeting():
    # среда 00:30 после вторничного собрания — прошедший вторник «вчера»
    assert previous_tuesday(_msk(2026, 12, 16, 0, 30)).date().isoformat() == "2026-12-15"


def test_collection_boundary_wednesday_0600():
    b = collection_boundary_for("2026-12-15")  # вторник
    assert (b.weekday(), b.hour, b.minute) == (2, 6, 0)
    assert b.date().isoformat() == "2026-12-16"


def test_collection_boundary_sunday_next_wednesday():
    b = collection_boundary_for("2026-12-13")  # воскресенье
    assert b.date().isoformat() == "2026-12-16"


def test_boundaries_end_after_midnight_next_day():
    b = build_boundaries("2026-12-15", "21:52", "00:30", end_recorded=True)
    assert b.start.isoformat() == "2026-12-15T21:52:00+03:00"
    assert b.end.isoformat() == "2026-12-16T00:30:00+03:00"
    assert b.end_known


def test_boundaries_duration_ok():
    b = build_boundaries("2026-12-15", "21:52", "00:30", end_recorded=True)
    assert (b.end - b.start).total_seconds() == 2 * 3600 + 38 * 60


def test_unknown_end_stays_unknown_with_technical_bound():
    """ТЗ §15.2: 06:00 — техническая граница, не конец; продолжительность не вычисляется."""
    b = build_boundaries("2026-12-15", "21:52", "", end_recorded=False)
    assert b.end is None and not b.end_known
    assert b.collection_boundary is not None
    assert any("MEETING_END_UNKNOWN" in a for a in b.anomalies)


def test_unknown_start_not_invented():
    b = build_boundaries("2026-12-15", "", "00:30", end_recorded=True)
    assert b.start is None
    assert any("MEETING_START_UNKNOWN" in a for a in b.anomalies)


def test_meeting_ending_before_midnight():
    b = build_boundaries("2026-12-15", "19:00", "21:00", end_recorded=True)
    assert b.end.date().isoformat() == "2026-12-15"


def test_duration_anomaly_flagged():
    b = build_boundaries("2026-12-15", "09:00", "22:00", end_recorded=True)
    assert any("DURATION_ANOMALY" in a for a in b.anomalies)


def test_month_and_year_crossover_boundary():
    b = collection_boundary_for("2026-12-29")  # вторник -> среда 30.12
    assert b.date().isoformat() == "2026-12-30"
    b2 = collection_boundary_for("2027-01-01")  # пятница -> среда 06.01
    assert b2.date().isoformat() == "2027-01-06"


def test_utc_to_msk_conversion_of_events():
    """Событие в UTC 21:23Z = 00:23 МСК следующего дня — попадает в интервал собрания 15.12."""
    from commune_secretary.yougile.source import normalize_event

    ev = normalize_event({"id": "e", "timestamp": "2026-12-15T21:23:00Z"}, "test")
    b = build_boundaries("2026-12-15", "21:52", "00:30", end_recorded=True)
    assert ev.timestamp >= b.start
    assert ev.timestamp <= b.end


def test_find_page_by_date_no_latest_modified_substitution():
    pages = [
        MeetingPage(
            page_uuid="p-old",
            title="Собрание 08.12.2026",
            updated_at=datetime(2026, 12, 10, tzinfo=None),
        ),
        MeetingPage(page_uuid="p-target", title="Собрание 15.12.2026"),
    ]
    match = find_meeting_page(pages, "2026-12-15")
    assert match.page is not None and match.page.page_uuid == "p-target"


def test_find_page_not_found_no_previous_meeting_substitution():
    pages = [MeetingPage(page_uuid="p-old", title="Собрание 08.12.2026")]
    match = find_meeting_page(pages, "2026-12-15")
    assert match.page is None
    assert "MEETING_PAGE_NOT_FOUND" in match.reason


def test_find_page_ambiguous():
    pages = [
        MeetingPage(page_uuid="p1", title="Собрание 15.12.2026"),
        MeetingPage(page_uuid="p2", title="Собрание 15.12.2026 (черновик)"),
    ]
    match = find_meeting_page(pages, "2026-12-15")
    assert match.page is None
    assert match.ambiguity_code == "MEETING_PAGE_AMBIGUOUS"
    assert len(match.candidates) == 2


def test_rerun_historical_experiment_regardless_of_today():
    """Повторный запуск исторической реконструкции не меняет дату собрания (ТЗ §13)."""
    b1 = build_boundaries("2026-12-15", "21:52", "00:30", end_recorded=True)
    b2 = build_boundaries("2026-12-15", "21:52", "00:30", end_recorded=True)
    assert b1.start == b2.start and b1.end == b2.end
