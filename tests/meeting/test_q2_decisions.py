"""ТЗ Q2 §5.3, часть 3: обязательные сценарии решений.

Ставки: класс записи (classify_decision), маркировка «Решение:»/«Решили:»,
версии/провенанс, стикеры, дословность source_text, честная подпись кандидата.
"""

from __future__ import annotations

from datetime import date

import pytest

from commune_secretary.meeting.decisions import (
    DecisionEvidence,
    classify_decision,
    extract_from_description,
    kind_label,
)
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


# 1. done без записи → not_recorded
def test_completed_without_record_is_not_recorded():
    out = _extract(None)
    assert out.kind is DecisionKind.NOT_RECORDED
    assert out.decisions == []


# 2. запись с датой другого собрания → historical
def test_other_meeting_date_is_historical():
    out = _extract("01.12 Старая договорённость")
    assert out.kind is DecisionKind.HISTORICAL
    rec = out.decisions[0]
    assert rec.kind is DecisionKind.HISTORICAL
    assert rec.belongs_to == "historical"


# 3. поздно изменённое описание без версии → candidate
def test_late_changed_description_without_version_is_candidate():
    out = _extract("Решение: купить насос", changed=True, hist=None)
    assert out.kind is DecisionKind.CANDIDATE_CURRENT
    assert out.decisions[0].kind is DecisionKind.CANDIDATE_CURRENT
    assert any("DECISION_VERSION_UNKNOWN" in d for d in out.diagnostics)


# 4. явное решение с доказанной версией в окне → confirmed_current
def test_explicit_decision_with_proven_version_is_confirmed():
    out = _extract("Решение: купить насос", changed=True, hist=True)
    assert out.kind is DecisionKind.CONFIRMED_CURRENT
    assert out.decisions[0].kind is DecisionKind.CONFIRMED_CURRENT


# 5. после конца до 06:00: без связи → candidate; с доказанной связью и версией → confirmed
def test_tail_record_linking_rules():
    # без доказанной связи (нет версии в окне) — кандидат
    kind, _ = classify_decision(
        DecisionEvidence(
            text="15.12 X", explicit_decision=True, belongs_to_current=True, existed_by_cutoff=False
        )
    )
    assert kind is DecisionKind.CANDIDATE_CURRENT
    # с доказанной связью и версией — подтверждённое текущее
    kind, _ = classify_decision(
        DecisionEvidence(
            text="15.12 X", explicit_decision=True, belongs_to_current=True, existed_by_cutoff=True
        )
    )
    assert kind is DecisionKind.CONFIRMED_CURRENT


# 6. стикеры «Статус»/«Ответственный»/«Кто поднял вопрос?» — не решения
def test_status_stickers_are_not_decisions():
    for title in ("Статус", "Ответственный", "Кто поднял вопрос?"):
        kind, _ = classify_decision(
            DecisionEvidence(text=f"{title}: значение", is_sticker=True, sticker_title=title)
        )
        assert kind is DecisionKind.NOT_RECORDED


# 7. две записи с одинаковой датой/текстом — разная провенанс, не склеиваются
def test_same_date_text_records_have_distinct_provenance():
    out = _extract("15.12 Участник Г дежурит\n15.12 Участник Г дежурит")
    assert len(out.decisions) == 2
    keys = {d.provenance_key for d in out.decisions}
    assert len(keys) == 2  # разные позиции записи — разные provenance
    refs = {d.evidence.reference for d in out.decisions}
    assert len(refs) == 2


# 8. незнакомая разметка не падает
def test_unknown_markup_does_not_crash():
    out = _extract("<div>**__жирный курсив__**</div>\n[[ссылка]]\n> цитата")
    assert out.kind is DecisionKind.NOT_RECORDED  # без маркировки — контекст
    assert out.decisions == []


# 9. source_text дословно: кириллица/HTML/Markdown/пунктуация
def test_source_text_verbatim():
    text = "15.12 Купить **насос** — «Грундфос», <b>срочно</b>!"
    out = _extract(text)
    assert out.decisions[0].text == text


# 10. candidate не подписывается «Решение»
def test_candidate_is_not_labeled_as_decision():
    label = kind_label(DecisionKind.CANDIDATE_CURRENT)
    assert label.startswith("Кандидат")
    assert not label.startswith("Записанное решение")


# Интеграция: датированная запись без доказанной версии — кандидат (ТЗ L580)
def test_dated_current_entry_without_proven_version_is_candidate():
    out = _extract("15.12 Назначить Антона дежурным")
    # запись даты сама по себе не доказывает, что версия текста существовала
    # на 06:00: подтверждение требует доказанной версии
    assert out.kind is DecisionKind.CANDIDATE_CURRENT
    assert out.decisions[0].kind is DecisionKind.CANDIDATE_CURRENT


# Интеграция: датированная запись с доказанной версией остаётся confirmed
def test_dated_current_entry_confirmed_with_proven_version():
    out = _extract("15.12 Назначить Антона дежурным", hist=True, changed=True)
    assert out.kind is DecisionKind.CONFIRMED_CURRENT
    assert out.decisions[0].kind is DecisionKind.CONFIRMED_CURRENT


# Датированная запись карточки, созданной в собрание: версия доказана
def test_dated_entry_on_card_created_in_meeting_is_confirmed():
    out = _extract("15.12 Назначить Антона дежурным", created=True)
    assert out.kind is DecisionKind.CONFIRMED_CURRENT
    assert out.decisions[0].kind is DecisionKind.CONFIRMED_CURRENT


# Невозможная календарная дата не роняет сборку (ТЗ §19.4: не угадывать)
@pytest.mark.parametrize("line", ["31.02 Сделать X", "29.02 Сделать X"])
def test_impossible_calendar_date_does_not_crash(line):
    out = extract_from_description(
        line,
        meeting_date=date(2025, 3, 4),
        task_uuid="u",
        task_public_id="RNDM-X",
        created_during_meeting=False,
        historical_version_available=None,
    )
    assert out.kind is DecisionKind.DATE_UNKNOWN
    assert out.decisions[0].belongs_to == "unknown"
    assert any("DECISION_DATE_AMBIGUOUS" in d for d in out.diagnostics)


# Контроль: корректная дата того же месяца обрабатывается штатно
def test_valid_leap_day_in_non_leap_year_is_unknown_but_feb_28_is_fine():
    out = extract_from_description(
        "28.02 Сделать X",
        meeting_date=date(2025, 3, 4),
        task_uuid="u",
        task_public_id="RNDM-X",
        created_during_meeting=False,
        historical_version_available=None,
    )
    assert out.decisions[0].belongs_to == "historical"
