"""Время шапки: примечание к времени, состояния и переход через полночь.

Фикстуры синтетические (без персональных данных коммуны). Покрывает
подтверждённый случай «начало 22:40, конец 02:35 и ремонт» и различает
ok / note / ambiguous / impossible / missing / contradiction.
"""

from __future__ import annotations

import datetime as _dt

from commune_secretary.meeting.header import parse_header, parse_time_field
from commune_secretary.meeting.timeline import local_meeting_bounds

REAL_SHAPE = (
    "Ведущий собрания: Ведущий\n"
    "Присутствуют: Участник\n"
    "Начало собрания: 22:40\n"
    "Конец собрания: 02:35 и ремонт\n"
)


def test_tail_note_extracted_verbatim_without_conflict():
    h, _ = parse_header(REAL_SHAPE)
    assert h.start_time == "22:40"
    assert h.start_time_state == "ok"
    assert h.start_time_raw == "22:40"
    assert h.start_time_note is None

    assert h.end_time == "02:35"
    assert h.end_time_raw == "02:35 и ремонт"
    assert h.end_time_note == "и ремонт"
    assert h.end_time_state == "note"
    # «и ремонт» — примечание к времени, а не ошибка формата/конфликт
    assert h.conflicts == []


def test_note_is_not_interpreted_as_repair_completion():
    h, _ = parse_header(REAL_SHAPE)
    assert h.end_time_note == "и ремонт"
    low = (h.end_time_note or "").lower()
    assert "законч" not in low and "заверш" not in low and "готов" not in low
    # исходная строка не исправлена
    assert h.end_time_raw == "02:35 и ремонт"


def test_real_shape_midnight_and_duration_3h55():
    h, _ = parse_header(REAL_SHAPE)
    b = local_meeting_bounds(_dt.date(2026, 12, 23), h.start_time, h.end_time)
    assert b.start == _dt.datetime(2026, 12, 23, 22, 40, tzinfo=b.start.tzinfo)
    assert b.end == _dt.datetime(2026, 12, 24, 2, 35, tzinfo=b.end.tzinfo)
    assert b.end - b.start == _dt.timedelta(hours=3, minutes=55)
    assert b.anomalies == []


def test_start_time_with_note():
    text = (
        "Начало собрания: 22:40 (ждали опоздавших)\n"
        "Конец собрания: 02:35 и ремонт\n"
    )
    h, _ = parse_header(text)
    assert h.start_time == "22:40"
    assert h.start_time_raw == "22:40 (ждали опоздавших)"
    assert h.start_time_note == "(ждали опоздавших)"
    assert h.start_time_state == "note"
    assert h.end_time_state == "note"
    assert h.conflicts == []


def test_single_digit_hour_1_27_supported():
    h, _ = parse_header("Начало собрания: 1:27\n")
    assert h.start_time == "1:27"
    assert h.start_time_raw == "1:27"
    assert h.start_time_state == "ok"
    assert h.conflicts == []
    assert parse_time_field("1:27")[0] == _dt.time(1, 27)
    assert parse_time_field("1.27 и уборка")[:3] == (_dt.time(1, 27), "и уборка", "note")


def test_multiple_different_clocks_are_ambiguous_not_guessed():
    text = "Начало собрания: 22:40\nКонец собрания: 02:35 или 03:00\n"
    h, _ = parse_header(text)
    assert h.end_time is None
    assert h.end_time_raw == "02:35 или 03:00"
    assert h.end_time_note == "или 03:00"
    assert h.end_time_state == "ambiguous"
    assert any("ambiguous end time" in c for c in h.conflicts)

    h2, _ = parse_header("Начало собрания: 22:40 / 23:10\n")
    assert h2.start_time is None
    assert h2.start_time_state == "ambiguous"
    assert any("ambiguous start time" in c for c in h2.conflicts)


def test_impossible_time_is_distinct_from_unreadable_text():
    for bad in ("25:00", "29:75", "02:350"):
        h, _ = parse_header(f"Конец собрания: {bad}\n")
        assert h.end_time is None
        assert h.end_time_raw == bad
        assert h.end_time_state == "impossible"
        assert any("unparseable end time" in c for c in h.conflicts)

    h, _ = parse_header("Начало собрания: около десяти\n")
    assert h.start_time is None
    assert h.start_time_raw == "около десяти"
    assert h.start_time_state == "impossible"
    assert any("unparseable start time" in c for c in h.conflicts)


def test_missing_time_field_state():
    h, _ = parse_header("Ведущий собрания: X\nНачало собрания: 22:40\n")
    assert h.end_time is None
    assert h.end_time_raw is None
    assert h.end_time_note is None
    assert h.end_time_state == "missing"
    assert h.start_time_state == "ok"
    assert h.conflicts == []

    empty, _ = parse_header("Начало собрания:\n")
    assert empty.start_time is None
    assert empty.start_time_raw is None
    assert empty.start_time_state == "missing"
    assert empty.conflicts == []


def test_equal_start_and_end_is_real_contradiction():
    text = "Начало собрания: 22:40\nКонец собрания: 22:40\n"
    h, _ = parse_header(text)
    assert h.start_time == "22:40" and h.end_time == "22:40"
    assert h.start_time_state == "contradiction"
    assert h.end_time_state == "contradiction"
    assert any("contradict" in c for c in h.conflicts)


def test_all_six_time_states_are_reachable_and_distinct():
    cases = {
        "ok": "Конец собрания: 02:35\n",
        "note": "Конец собрания: 02:35 и ремонт\n",
        "ambiguous": "Конец собрания: 02:35 или 03:00\n",
        "impossible": "Конец собрания: 25:00\n",
        "missing": "Ведущий собрания: X\n",
    }
    states = {}
    for expected, text in cases.items():
        h, _ = parse_header(text)
        states[expected] = h.end_time_state
    h, _ = parse_header("Начало собрания: 22:40\nКонец собрания: 22:40\n")
    states["contradiction"] = h.end_time_state
    assert states == {k: k for k in cases} | {"contradiction": "contradiction"}
