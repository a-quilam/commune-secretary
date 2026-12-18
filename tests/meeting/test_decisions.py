"""Тесты извлечения решений (ТЗ §31.7)."""

from __future__ import annotations

from datetime import date

from commune_secretary.meeting.decisions import extract_from_description
from commune_secretary.meeting.models import DecisionKind

D15 = date(2026, 12, 15)


def _extract(desc, *, created=False, hist=None, changed=False):
    return extract_from_description(
        desc,
        meeting_date=D15,
        task_uuid="u",
        task_public_id="RNDM-X",
        created_during_meeting=created,
        historical_version_available=hist,
        changed_in_window=changed,
    )


def _extract_proven(desc):
    """Датированная запись с доказанной версией текста (история + правка в окне)."""
    return _extract(desc, hist=True, changed=True)


def test_decision_dated_current_meeting():
    out = _extract_proven("15.12 Купить новый насос")
    assert out.kind is DecisionKind.CONFIRMED_CURRENT
    assert out.decisions[0].text == "15.12 Купить новый насос"
    assert out.decisions[0].belongs_to == "current"


def test_decision_dated_current_meeting_without_version_is_candidate():
    """ТЗ L580: запись даты сама по себе не доказывает версию текста на 06:00."""
    out = _extract("15.12 Купить новый насос")
    assert out.kind is DecisionKind.CANDIDATE_CURRENT
    assert out.decisions[0].belongs_to == "current"  # дата распознана


def test_decision_dated_previous_meeting_is_historical():
    out = _extract("24.11 Борис спросит у всех и сделает сводку")
    assert out.kind is DecisionKind.HISTORICAL
    assert out.decisions[0].belongs_to == "historical"
    assert out.decisions[0].recorded_date == "24.11"


def test_decision_with_colon_format():
    out = _extract_proven("15.12: Антон дежурит на следующем собрании")
    assert out.kind is DecisionKind.CONFIRMED_CURRENT


def test_decision_full_date_format():
    out = _extract("15.12.2026 Распределить зоны дежурства")
    assert out.decisions[0].belongs_to == "current"
    assert out.decisions[0].recorded_date == "15.12.2026"


def test_bold_date_format():
    out = _extract_proven("**15.12** Проверить кешбек")
    assert out.kind is DecisionKind.CONFIRMED_CURRENT


def test_multiple_entries_current_and_historical():
    out = _extract("08.12 Старая договорённость\n15.12 Новая договорённость")
    assert out.kind is DecisionKind.CONFLICTING
    belongs = {d.belongs_to for d in out.decisions}
    assert belongs == {"historical", "current"}


def test_new_year_crossover_january_meeting():
    """ТЗ §19.4: собрание в январе, запись 24.12 — прошлый год, не будущий."""
    out = extract_from_description(
        "24.12 Праздничное дежурство",
        meeting_date=date(2027, 1, 5),
        task_uuid="u",
        task_public_id=None,
        created_during_meeting=False,
        historical_version_available=None,
    )
    assert out.decisions[0].belongs_to == "historical"


def test_ambiguous_year_stays_unknown():
    """Дата без года, которую нельзя однозначно привязать — неопределённость."""
    out = _extract("01.06 Что-то летнее")
    assert out.kind is DecisionKind.DATE_UNKNOWN
    assert all(d.belongs_to == "unknown" for d in out.decisions)


def test_date_inside_content_is_not_date_header():
    """Дата внутри содержания решения не является заголовком записи (ТЗ §19.3)."""
    out = _extract("Купить 15 мешков цемента до весны")
    assert out.decisions == [] or out.kind is DecisionKind.NOT_RECORDED


def test_undated_new_card_is_candidate():
    out = _extract("Забанили. Борис напишет.", created=True, hist=False)
    assert out.kind is DecisionKind.CANDIDATE_CURRENT
    assert any("DECISION_VERSION_UNKNOWN" in c for c in out.diagnostics)


def test_undated_old_card_is_context_not_decision():
    out = _extract("Контекст вопроса, постановка.", created=False)
    assert out.kind is DecisionKind.NOT_RECORDED
    assert out.decisions == []


def test_empty_description():
    out = _extract(None)
    assert out.kind is DecisionKind.NOT_RECORDED


def test_verbatim_text_preserved_no_paraphrase():
    text = "15.12 Антон дежурит   с  нечетными   пробелами"
    out = _extract(text)
    assert out.decisions[0].text == text  # дословно, включая пробелы


def test_list_item_date_entry():
    out = _extract_proven("- 15.12 Назначить следующего дежурного")
    assert out.kind is DecisionKind.CONFIRMED_CURRENT
