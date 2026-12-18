"""Тесты шапки и дежурных пунктов (ТЗ §31.3)."""

from __future__ import annotations

from commune_secretary.meeting.duties import parse_duty_blocks
from commune_secretary.meeting.header import parse_header

SAMPLE = """Ведущий собрания: Илья

Присутствуют: Влад, Яся, Сашкинс, Жанна, Хаэлис, Эдя, Ден, Рома
Опоздавшие:
Отсутствуют: Леша Мультик(?), Аля, Илья

Начало собрания: 21:52
Конец собрания: 00:30
"""


def _h(text):
    header, rest = parse_header(text)
    return header, rest


def test_basic_fields_extracted():
    h, rest = _h(SAMPLE)
    assert h.host == "Илья"
    assert h.present == ["Влад", "Яся", "Сашкинс", "Жанна", "Хаэлис", "Эдя", "Ден", "Рома"]
    assert h.start_time == "21:52"
    assert h.end_time == "00:30"
    assert h.present_field_present and h.late_field_present and h.absent_field_present


def test_empty_late_list_is_empty_not_negative():
    h, _ = _h(SAMPLE)
    # ТЗ §14.1: незаполненный список не превращается в «Никто не опоздал»
    assert h.late == []
    assert h.late_field_present is True


def test_verbatim_names_preserved_with_question_marks():
    h, _ = _h(SAMPLE)
    assert "Леша Мультик(?)" in h.absent  # «(?)» не удаляется
    assert h.absent == ["Леша Мультик(?)", "Аля", "Илья"]


def test_host_among_absents_recorded_not_fixed():
    h, _ = _h(SAMPLE)
    # ТЗ §14.1: противоречие сохраняется, диагностируется
    assert any("host listed as absent" in c for c in h.conflicts)
    assert h.host == "Илья" and "Илья" in h.absent


def test_missing_field_vs_empty_field():
    text = "Присутствуют: Влад\n\nНачало собрания: 21:00\n"
    h, _ = _h(text)
    assert h.host is None
    assert h.absent_field_present is False  # поля нет
    assert h.late_field_present is False


def test_missing_start_time():
    text = "Ведущий собрания: X\nПрисутствуют: Y\n"
    h, _ = _h(text)
    assert h.start_time is None


def test_unparseable_time_diagnosed():
    text = "Начало собрания: около десяти\n"
    h, _ = _h(text)
    assert h.start_time is None
    assert any("unparseable start" in c for c in h.conflicts)


def test_unknown_blocks_kept():
    text = "Ведущий собрания: X\nСовсем неизвестное поле: значение 42\n"
    h, _ = _h(text)
    assert any("Совсем неизвестное поле" in b["line"] for b in h.unknown_blocks)


def test_bold_markdown_labels_are_recognised():
    """YouGile — Markdown-вики: метка «**Ведущий собрания:**» обрамлена целиком,
    двоеточие внутри обрамления. Метка распознаётся, значение дословно."""
    text = "**Ведущий собрания:** Вед\n**Присутствуют:** А, Б\n**Начало собрания:** 19:00\n**Конец собрания:** 21:00\n"
    h, _ = _h(text)
    assert h.host == "Вед"
    assert h.present == ["А", "Б"]
    assert h.start_time == "19:00"
    assert h.end_time == "21:00"
    assert h.unknown_blocks == []


def test_underscore_markdown_labels_are_recognised():
    h, _ = _h("__Ведущий собрания:__ Вед\nПрисутствуют: А, Б\n")
    assert h.host == "Вед"
    assert h.present == ["А", "Б"]
    assert h.unknown_blocks == []


def test_markdown_emphasis_in_value_stays_verbatim():
    """Обрамление снимается только с метки: значение не переписывается (ТЗ §14)."""
    h, _ = _h("Ведущий собрания: Вед **(?)**\nПрисутствуют: А, Б\n")
    assert h.host == "Вед **(?)**"


def test_bold_label_with_empty_value_is_not_guessed():
    h, _ = _h("**Ведущий собрания:**\nПрисутствуют: А, Б\n")
    assert h.host is None


def test_meeting_date_from_title_line():
    text = "Собрание 15.12.2026\nВедущий собрания: X\n"
    h, _ = _h(text)
    assert h.meeting_date == "2026-12-15"


def test_html_inserts_decoded_not_executed():
    text = "Ведущий собрания: <b>Илья</b>\nПрисутствуют: <i>Влад</i><script>alert(1)</script>\n"
    h, _ = _h(text)
    assert h.host == "Илья"
    assert "Влад" in h.present[0]
    assert "script" not in h.present[0].lower()


def test_duties_checklists_tables_preserved():
    rest = """## Дежурные пункты

- [ ] Проверка донатов за неделю
- [x] Проверка дежурства

| Участник | Зона |
| -------- | ---- |
| Илья | Кухня |
"""
    blocks = parse_duty_blocks(rest)
    kinds = [b.kind for b in blocks]
    assert kinds.count("checklist") == 2  # каждый пункт отдельно
    cl = [b for b in blocks if b.kind == "checklist"]
    assert cl[0].checked is False and cl[1].checked is True
    assert "Проверка донатов за неделю" in cl[0].text
    table = next(b for b in blocks if b.kind == "table")
    assert "| Участник | Зона |" in table.text


def test_unchecked_checkbox_stays_unchecked():
    """ТЗ §14.2: незакрытый чекбокс не становится «невыполненным решением»."""
    blocks = parse_duty_blocks("- [ ] Разбор Сбербокса")
    assert blocks[0].checked is False


def test_duties_order_preserved():
    rest = "- [ ] Первое\n- [ ] Второе\n- [x] Третье\n"
    blocks = parse_duty_blocks(rest)
    texts = [b.text for b in blocks]
    assert texts[0].startswith("- [ ] Первое")
    assert texts[2].startswith("- [x] Третье")
