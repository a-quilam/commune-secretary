"""Время шапки с точкой-разделителем (ТЗ Q1 §D; реальный случай 24.11.2026).

Люди пишут «22.00». Правило одного разделителя в `parse_clock` уже было,
но на входе шапки стояло более узкое правило «только двоеточие»: начало
собрания отбрасывалось как неразборчивое → `MEETING_START_UNKNOWN` →
правило «конец после полуночи — следующий день» не применялось (1:27
трактовался как 01:27 того же дня, до собрания) → интервал вырожден →
пустой протокол, хотя карточки на собрании создавались и переносились.

Обезличенная фикстура; реальные имена не используются.
"""

from __future__ import annotations

import datetime as _dt

from commune_secretary.meeting.header import parse_clock, parse_header
from commune_secretary.meeting.timeline import local_meeting_bounds


def _header_start(text: str) -> tuple[str | None, list[str]]:
    h, _ = parse_header(text)
    return h.start_time, h.conflicts


def test_dot_separator_parsed_by_parse_clock():
    assert parse_clock("22.00") == _dt.time(22, 0)
    assert parse_clock("1:27") == _dt.time(1, 27)


def test_dot_start_kept_by_header_not_dropped():
    start, conflicts = _header_start("Начало собрания: 22.00\n")
    assert start == "22.00"
    assert conflicts == []


def test_dot_end_kept_by_header():
    h, _ = parse_header("Конец собрания: 01.15\n")
    assert h.end_time == "01.15"
    assert h.conflicts == []


def test_dot_start_and_post_midnight_end_give_next_day_end():
    """Связка шапка → границы: 22.00 → 1:27 — конец на следующий день."""
    h, _ = parse_header("Начало собрания: 22.00\nКонец собрания: 1:27\n")
    bounds = local_meeting_bounds(_dt.date(2026, 11, 24), h.start_time, h.end_time)
    assert bounds.start == _dt.datetime(2026, 11, 24, 22, 0, tzinfo=bounds.start.tzinfo)
    assert bounds.end == _dt.datetime(2026, 11, 25, 1, 27, tzinfo=bounds.end.tzinfo)
    assert bounds.anomalies == []


def test_real_2411_shape_no_start_unknown():
    """Форма реальной страницы 24.11.2026 (без персональных данных)."""
    text = (
        "Ведущий собрания: Ведущий\n"
        "Присутствуют: Участник\n"
        "Начало собрания: 22.00\n"
        "Конец собрания: 1:27\n"
    )
    h, _ = parse_header(text)
    assert h.start_time == "22.00"
    bounds = local_meeting_bounds(_dt.date(2026, 11, 24), h.start_time, h.end_time)
    assert not any("MEETING_START_UNKNOWN" in a for a in bounds.anomalies)
    assert not any("MEETING_END_UNKNOWN" in a for a in bounds.anomalies)


def test_garbage_time_still_diagnosed_as_unparseable():
    """Мусор по-прежнему не принимается и диагностируется."""
    start, conflicts = _header_start("Начало собрания: около десяти\n")
    assert start is None
    assert any("unparseable start" in c for c in conflicts)


def test_dot_end_with_note_keeps_note_and_midnight_rollover():
    """Точка-разделитель + примечание: 22.00 -> 02.35 и ремонт (следующий день)."""
    text = "Начало собрания: 22.00\nКонец собрания: 02.35 и ремонт\n"
    h, _ = parse_header(text)
    assert h.start_time == "22.00"
    assert h.end_time == "02.35"
    assert h.end_time_raw == "02.35 и ремонт"
    assert h.end_time_note == "и ремонт"
    assert h.start_time_state == "ok"
    assert h.end_time_state == "note"
    assert h.conflicts == []
    bounds = local_meeting_bounds(_dt.date(2026, 11, 24), h.start_time, h.end_time)
    assert bounds.start == _dt.datetime(2026, 11, 24, 22, 0, tzinfo=bounds.start.tzinfo)
    assert bounds.end == _dt.datetime(2026, 11, 25, 2, 35, tzinfo=bounds.end.tzinfo)
    assert bounds.anomalies == []
