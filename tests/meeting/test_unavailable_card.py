"""Карточка, созданная на собрании, недоступна источником (ТЗ §7.1, §8.2).

Событие создания карточки есть в окне собрания, но сама карточка источник не
отдаёт (tasks_incomplete). Вопрос остаётся в протоколе — карточку действительно
создали на собрании, исключить её означало бы потерять вопрос. В пользовательском
тексте при этом не должно быть UUID (§7.1): заголовком становится явная пометка.
Обезличенная фикстура: реальный случай — 08.12.2026, восьмой «вопрос» с голым UUID.
"""

from __future__ import annotations

from datetime import UTC, datetime

from commune_secretary.meeting.models import Membership
from commune_secretary.meeting.protocol import BuildInput, MeetingBuilder
from commune_secretary.meeting.rendering import (
    UNAVAILABLE_CARD_LABEL,
    _card_label,
    _link_or_id,
    render_markdown,
    render_rich_json,
    render_strict_text,
)
from commune_secretary.yougile.models import BoardEvent, EventType, MeetingPage

GONE_UUID = "00000000-0000-4000-8000-00000000dead"


def ts(msk: str) -> datetime:
    return datetime.fromisoformat(msk).astimezone(UTC)


PAGE = MeetingPage(
    page_uuid="page-0000",
    title="Собрание 08.12.2026",
    content_markdown="Ведущий собрания: Ведущий\n\nПрисутствуют: Участник\n",
)


def _build_with_unavailable_card():
    """Событие создания есть, карточки в tasks нет — как в реальном снимке."""
    events = [
        BoardEvent(
            event_id="e-gone",
            timestamp=ts("2026-12-09T00:10:03+03:00"),
            task_uuid=GONE_UUID,
            event_type=EventType.TASK_CREATED,
        ),
    ]
    return MeetingBuilder().build(
        BuildInput(
            page=PAGE,
            meeting_date="2026-12-08",
            board_events=events,
            tasks={},
            task_histories={},
            data_origin="synthetic",
        )
    )


def _question(out):
    assert out.model is not None
    (q,) = out.model.questions
    return q


def test_unavailable_card_stays_in_protocol_as_confirmed_new_question():
    out = _build_with_unavailable_card()
    q = _question(out)
    # вопрос не потерян: создание зафиксировано событием в окне собрания
    assert q.membership is Membership.CONFIRMED
    assert q.card.title is None
    assert q.card.public_id is None
    assert q.card.exists_now is False
    assert "DECISION_SOURCE_UNAVAILABLE" in " ".join(q.diagnostics)


def test_card_label_is_human_readable_not_uuid():
    out = _build_with_unavailable_card()
    q = _question(out)
    assert _card_label(q.card) == UNAVAILABLE_CARD_LABEL
    assert _link_or_id(q.card) == UNAVAILABLE_CARD_LABEL
    assert GONE_UUID not in UNAVAILABLE_CARD_LABEL


def test_uuid_absent_from_all_user_facing_representations():
    out = _build_with_unavailable_card()
    assert out.doc is not None
    texts = {
        "protocol.txt": render_strict_text(out.doc),
        "protocol.md": render_markdown(out.doc),
        "rich_payload.json": str(render_rich_json(out.doc)),
    }
    for name, text in texts.items():
        assert GONE_UUID not in text, f"UUID leaked into {name}"
        assert UNAVAILABLE_CARD_LABEL in text, f"no label in {name}"


def test_labelled_card_keeps_position_at_end_of_new_questions():
    """Время создания не установлено → вопрос идёт после датированных."""
    events = [
        BoardEvent(
            event_id="e-dated",
            timestamp=ts("2026-12-08T23:29:34+03:00"),
            task_uuid="u-dated",
            event_type=EventType.TASK_CREATED,
        ),
        BoardEvent(
            event_id="e-gone",
            timestamp=ts("2026-12-09T00:10:03+03:00"),
            task_uuid=GONE_UUID,
            event_type=EventType.TASK_CREATED,
        ),
    ]
    out = MeetingBuilder().build(
        BuildInput(
            page=PAGE,
            meeting_date="2026-12-08",
            board_events=events,
            tasks={},
            task_histories={},
            data_origin="synthetic",
        )
    )
    assert out.model is not None
    labels = [_card_label(q.card) for q in out.model.questions]
    assert labels[-1] == UNAVAILABLE_CARD_LABEL
