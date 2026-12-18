"""Тесты ссылок на карточки: allowlist, повторная валидация, единый url_builder (ТЗ Q3 §A)."""

from __future__ import annotations

from commune_secretary.surveys.models import PersonRef, SurveyPlan, SurveyPlanItem
from commune_secretary.surveys.planning import SurveyPlanner
from commune_secretary.yougile.links import (
    ALLOWED_YOUGILE_HOSTS,
    NO_LINK_LABEL,
    make_url_builder,
    task_url,
    verified_team_base,
)
from commune_secretary.yougile.models import Task
from commune_secretary.yougile.source import normalize_task

BASE_EXAMPLE = "https://yougile.com/team/example-team/#RNDM-100"
BASE = "https://yougile.com/team/example-team/"


def test_verified_team_base_accepts_valid_example():
    assert verified_team_base(BASE_EXAMPLE, "RNDM-100") == BASE


def test_verified_team_base_without_trailing_slash_path():
    assert verified_team_base("https://ru.yougile.com/team/team2/#RNDM-7", "RNDM-7") == (
        "https://ru.yougile.com/team/team2/"
    )


def test_task_url_invalid_port_degrades_to_none():
    """Невалидный порт в base не роняет сборку: urlsplit валидирует порт лениво,
    поэтому доступ к .port падает уже вне try вызывающего (ТЗ §6.1: иначе None)."""
    for bad in ("https://yougile.com:bad/team/x/", "https://yougile.com:99999/team/x/"):
        assert task_url(bad, "RNDM-1") is None
        assert verified_team_base(f"{bad}#RNDM-1", "RNDM-1") is None


def test_verified_team_base_rejects_bad_cases():
    cases = [
        None,
        "",
        "http://yougile.com/team/x/#RNDM-100",  # не https
        "https://evil.example/team/x/#RNDM-100",  # чужой host
        "https://yougile.com:8443/team/x/#RNDM-100",  # port
        "https://yougile.com:bad/team/x/#RNDM-100",  # нечисловой порт
        "https://yougile.com:99999/team/x/#RNDM-100",  # порт вне диапазона
        "https://user:pass@yougile.com/team/x/#RNDM-100",  # userinfo
        "https://yougile.com/team/x/?token=1#RNDM-100",  # query
        "https://yougile.com/board/x/#RNDM-100",  # чужой path
        "https://yougile.com/team/x/#RNDM-999",  # fragment ≠ expected_id
        "https://yougile.com/team/x/#bad id",  # невалидный публичный ID
    ]
    for url in cases:
        assert verified_team_base(url, "RNDM-100") is None


def test_expected_id_must_be_valid_public_id():
    assert verified_team_base(BASE_EXAMPLE, "rndm-100") is None  # нижний регистр
    assert verified_team_base(BASE_EXAMPLE, "") is None
    assert verified_team_base(BASE_EXAMPLE, None) is None


def test_task_url_builds_and_revalidates_base():
    assert task_url(BASE, "RNDM-100") == BASE + "#RNDM-100"
    # повторная валидация: base с fragment/query/userinfo/port отклоняется
    assert task_url(BASE + "#RNDM-100", "RNDM-100") is None
    assert task_url("https://user@yougile.com/team/x/", "RNDM-100") is None
    assert task_url("https://yougile.com/team/x/?q=1", "RNDM-100") is None
    assert task_url("https://yougile.com:443/team/x/", "RNDM-100") is None
    assert task_url("https://rf.yougile.com/team/x/", "RNDM-9") == (
        "https://rf.yougile.com/team/x/#RNDM-9"
    )


def test_task_url_rejects_invalid_public_id():
    assert task_url(BASE, "rndm-100") is None
    assert task_url(BASE, "RNDM") is None
    assert task_url(BASE, "") is None
    assert task_url(None, "RNDM-100") is None
    assert task_url(BASE, None) is None


def test_allowlist_exact_hosts():
    assert frozenset({"yougile.com", "ru.yougile.com", "rf.yougile.com"}) == ALLOWED_YOUGILE_HOSTS


def test_no_base_no_fake_links():
    """Нет подтверждённой базы — ссылок нет (ТЗ Q3 §A)."""
    builder = make_url_builder(None)
    raw = {"id": "u1", "taskId": "RNDM-100", "title": "Карточка"}
    t = normalize_task(raw, url_builder=builder)
    assert t.url is None
    assert t.public_id == "RNDM-100"


def test_invalid_url_never_clickable():
    """Невалидные данные не превращаются в ссылку (ТЗ Q3 §A)."""
    builder = make_url_builder(BASE)
    for raw in (
        {"id": "u1", "taskId": "rndm-100"},  # неверный ID
        {"id": "u1"},  # нет ID
        {"id": "u1", "publicId": "RNDM-100!"},  # мусор в ID
        "not-a-dict",  # мусор вместо raw
    ):
        t = normalize_task(raw if isinstance(raw, dict) else {}, url_builder=builder)
        assert t.url is None


def test_same_card_url_in_protocol_and_survey():
    """Один url_builder: ссылка карточки совпадает в протоколе и опросе (ТЗ Q3 §A)."""
    builder = make_url_builder(BASE)
    t = normalize_task({"id": "u1", "taskId": "RNDM-100"}, url_builder=builder)
    assert t.url == "https://yougile.com/team/example-team/#RNDM-100"
    # опрос получает ту же ссылку через ту же Task.url (planning.py не строит URL сам)
    person = PersonRef(raw_name="Глеб")
    item = SurveyPlanItem(
        task_uuid=t.uuid,
        public_id=t.public_id,
        title=t.title or "",
        url=t.url,
        column_title=None,
        assignees=[person],
        sources=None,
    )
    draft = SurveyPlanner.draft_for_person(
        person, [item], SurveyPlan(cycle_id="c", meeting_date=None, collected_at=None)
    )
    assert "https://yougile.com/team/example-team/#RNDM-100" in draft


def test_survey_draft_neutral_label_without_link():
    person = PersonRef(raw_name="Глеб")
    item = SurveyPlanItem(
        task_uuid="u1",
        public_id="RNDM-101",
        title="Без базы",
        url=None,
        column_title=None,
        assignees=[person],
        sources=None,
    )
    draft = SurveyPlanner.draft_for_person(
        person, [item], SurveyPlan(cycle_id="c", meeting_date=None, collected_at=None)
    )
    assert f"YouGile: RNDM-101 ({NO_LINK_LABEL})" in draft
    assert "ссылка недоступна" not in draft
    item2 = SurveyPlanItem(
        task_uuid="u2",
        public_id=None,
        title="Нет и ID",
        url=None,
        column_title=None,
        assignees=[person],
        sources=None,
    )
    draft2 = SurveyPlanner.draft_for_person(
        person, [item2], SurveyPlan(cycle_id="c", meeting_date=None, collected_at=None)
    )
    assert f"YouGile: {NO_LINK_LABEL}" in draft2


def test_task_without_link_keeps_neutral_label_in_strict_protocol():
    """Протокол: без ссылки — ID и нейтральная подпись, фиктивного URL нет."""
    t = Task(uuid="u1", public_id="RNDM-101", title="Без ссылки")

    class _Card:
        url = t.url
        public_id = t.public_id
        task_uuid = t.uuid

    from commune_secretary.meeting.rendering import _link_or_id

    assert _link_or_id(_Card()) == "RNDM-101 — Ссылка не подтверждена"
