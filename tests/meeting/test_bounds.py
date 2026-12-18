"""Q1 §D/§E: page_date, parse_clock, local_meeting_bounds, выбор страницы."""

from __future__ import annotations

from datetime import date
from datetime import time as dtime

from commune_secretary.clock import msk
from commune_secretary.meeting.header import page_date, parse_clock
from commune_secretary.meeting.timeline import find_meeting_page, local_meeting_bounds
from commune_secretary.yougile.models import MeetingPage

# ==== E.6: page_date ====


def test_page_date_accepts_documented_forms():
    assert page_date("Собрание 1.12.2026") == "2026-12-01"
    assert page_date("Собрание 24.11.2026") == "2026-11-24"
    assert page_date("Собрание 08.12.2026") == "2026-12-08"
    assert page_date("Собрание 15.12.2026") == "2026-12-15"
    assert page_date(" Собрание 15.12.2026 ") == "2026-12-15"
    assert page_date("СОБРАНИЕ 15.12.2026") == "2026-12-15"


def test_page_date_rejects_non_meeting_and_invalid_dates():
    assert page_date("Шаблон") is None
    assert page_date("Собрание") is None
    assert page_date("Собрание 32.13.2026") is None
    assert page_date("Собрание 31.02.2026") is None  # невозможная дата
    assert page_date("Собрание 15.12.2026 (черновик)") is None  # не точное совпадение
    assert page_date("Протокол 15.12.2026") is None
    assert page_date(None) is None
    assert page_date("") is None


# ==== E.7: parse_clock ====


def test_parse_clock_documented_forms():
    assert parse_clock("22.00") == dtime(22, 0)  # точка-разделитель
    assert parse_clock("1:27") == dtime(1, 27)
    assert parse_clock("21:52") == dtime(21, 52)


def test_parse_clock_garbage_is_none():
    for bad in ("", None, "abc", "22", "22:5", "25.00", "21:52:30", " 21:52 x"):
        assert parse_clock(bad) is None


# ==== E.8: local_meeting_bounds ====


def test_bounds_1512_crossover_end_and_cutoff():
    b = local_meeting_bounds(date(2026, 12, 15), "21:52", "00:30")
    start, end, cutoff = b  # распаковка (start, end, cutoff) по ТЗ Q1 §D
    assert start == msk(2026, 12, 15, 21, 52)
    assert end == msk(2026, 12, 16, 0, 30)  # конец после полуночи — 16.12 MSK
    assert cutoff == msk(2026, 12, 16, 6, 0)
    assert b.anomalies == []


def test_bounds_dot_separator_rollover():
    b = local_meeting_bounds(date(2026, 11, 24), "22.00", "1:27")
    assert b.start == msk(2026, 11, 24, 22, 0)
    assert b.end == msk(2026, 11, 25, 1, 27)  # 24.11 22.00–1:27 -> 25.11 01:27


def test_bounds_unknown_end_is_technical_window_not_end():
    b = local_meeting_bounds(date(2026, 12, 1), "21:52", "")
    assert b.end is None
    assert b.cutoff == msk(2026, 12, 2, 6, 0)  # техническое окно [start, cutoff]
    assert any("MEETING_END_UNKNOWN" in a for a in b.anomalies)
    assert not any("06:00" in a and "end" in a.lower() for a in b.anomalies)


def test_bounds_missing_end_argument_same_as_empty():
    b = local_meeting_bounds(date(2026, 12, 1), "21:52", None)
    assert b.end is None
    assert any("MEETING_END_UNKNOWN" in a for a in b.anomalies)


def test_bounds_end_after_cutoff_conflict_not_silently_cut():
    b = local_meeting_bounds(date(2026, 12, 15), "21:52", "07:00")
    assert any(a.startswith("BOUNDARY_CONFLICT") for a in b.anomalies)
    assert b.end == msk(2026, 12, 16, 7, 0)  # значение не обрезается


def test_bounds_equal_hours_is_anomaly_not_24h():
    b = local_meeting_bounds(date(2026, 12, 15), "22:00", "22:00")
    assert b.end == b.start
    assert any("MEETING_DURATION_ANOMALY" in a for a in b.anomalies)


def test_bounds_unknown_start_partial():
    b = local_meeting_bounds(date(2026, 12, 15), "", "00:30")
    assert b.start is None
    assert any("MEETING_START_UNKNOWN" in a for a in b.anomalies)


def test_bounds_unparseable_texts_reported():
    b = local_meeting_bounds(date(2026, 12, 15), "abc", "junk")
    assert b.start is None and b.end is None
    assert any("unparseable start" in a for a in b.anomalies)
    assert any("unparseable end" in a for a in b.anomalies)


def test_bounds_end_before_midnight_no_anomaly():
    b = local_meeting_bounds(date(2026, 12, 15), "19:00", "21:00")
    assert b.end == msk(2026, 12, 15, 21, 0)
    assert b.anomalies == []


# ==== Выбор страницы (ТЗ Q1 §D) ====


def test_two_exact_same_titles_are_ambiguous():
    pages = [
        MeetingPage(page_uuid="p1", title="Собрание 15.12.2026"),
        MeetingPage(page_uuid="p2", title="Собрание 15.12.2026"),
    ]
    match = find_meeting_page(pages, "2026-12-15")
    assert match.page is None  # последнее не берётся
    assert match.ambiguity_code == "MEETING_PAGE_AMBIGUOUS"
    assert len(match.candidates) == 2


def test_template_page_is_excluded():
    pages = [MeetingPage(page_uuid="tpl", title="Шаблон")]
    match = find_meeting_page(pages, "2026-12-15")
    assert match.page is None
    assert "MEETING_PAGE_NOT_FOUND" in (match.reason or "")
