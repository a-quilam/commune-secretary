"""Pure component tests. No production data, credentials, Telegram or YouGile."""

import copy
import json
from types import SimpleNamespace

import pytest

from commune_secretary.meeting.compact_publication import _duty_blocks, _table
from commune_secretary.publication_blocks import (
    block_count,
    details,
    exceeds_limits,
    para,
    rich,
    title_link,
    visible_text,
)
from commune_secretary.surveys.publication import build_snapshot, render_summary_rich


def ref(name, tid=None):
    return dict(
        raw_name=name,
        member_tg_id=tid,
        member_display_name="TG profile" if tid else None,
        status="resolved" if tid else "not_registered",
    )


def item(n, refs, eligible=(), code="RESOLVED"):
    return dict(
        task_uuid=f"t{n}",
        public_id=f"DEMO-{n}",
        title=f"Задача {n}",
        url=f"https://ru.yougile.com/team/example/#DEMO-{n}",
        assignees=refs,
        assignments=[dict(tg_user_id=i, delivery_eligible=True) for i in eligible],
        merge_code=code,
    )


def snapshot(items, delivered, answers=None, comments=None):
    ready = {}
    for i in items:
        for a in i["assignments"]:
            if a["delivery_eligible"]:
                ready.setdefault(a["tg_user_id"], []).append({"task_uuid": i["task_uuid"]})
    plan = dict(
        items=items,
        ready_recipients=[dict(tg_user_id=k, items=v) for k, v in ready.items()],
        checksum="example",
    )
    before = copy.deepcopy(plan)
    s = build_snapshot(
        plan,
        delivered,
        answers or {},
        comments or {},
        cycle_date="2026-01-06",
        frozen_at="2026-01-06T18:30:00+00:00",
        frozen_at_msk="2026-01-06T21:30:00+03:00",
    )
    assert plan == before
    return s


@pytest.mark.parametrize("status", ["done", "in_progress", "postponed", "blocked"])
def test_any_status_is_full_answer(status):
    s = snapshot(
        [item(1, [ref("Анна", 10)], [10])], {10: "delivered"}, {(10, "t1"): {"status": status}}
    )
    assert s["counters"]["answered_assignments"] == 1
    assert s["counters"]["recipients_by_status"]["answered"] == 1


def test_mixed_response_and_missing():
    s = snapshot(
        [item(1, [ref("АННА", 10), ref("Борис", 20), ref("Вера")], [10, 20])],
        {10: "delivered", 20: "delivered"},
        {(10, "t1"): {"status": "blocked", "comment": "Текст <буквально> & без обрезки"}},
    )
    assert s["counters"]["tasks"] == 1
    assert s["counters"]["delivered_assignments"] == 2
    assert s["counters"]["answered_assignments"] == 1
    assert len(s["rows"]) == 3
    t = visible_text(render_summary_rich(s))
    assert t.count("Задача 1") == 1
    assert "Анна" in t and "Борис" in t and "Вера" in t
    assert "TG profile" not in t
    assert "Текст <буквально> & без обрезки" in t
    assert "опрос доставлен, ответа нет" in t
    assert "опрос не отправлен" in t


def test_recipient_partial_counts_answers_not_task_completion():
    s = snapshot(
        [item(1, [ref("Анна", 10)], [10]), item(2, [ref("Анна", 10)], [10])],
        {10: "delivered"},
        {(10, "t1"): {"status": "in_progress"}},
    )
    assert s["counters"]["recipients_by_status"]["partially_answered"] == 1
    assert s["counters"]["answered_assignments"] == 1


def test_unknown_and_unassigned_not_same():
    s = snapshot(
        [
            item(1, [ref("Вера")], code="UNRESOLVED"),
            item(2, [], code="UNASSIGNED"),
            item(3, [], code="UNRESOLVED"),
        ],
        {},
    )
    assert [r["status_code"] for r in s["rows"]] == ["not_polled", "unassigned", "not_polled"]
    t = visible_text(render_summary_rich(s))
    assert "Вера" in t and "Без ответственного" in t and "Не удалось опросить" in t
    assert "Имя ответственного не установлено" in t


def test_comment_only_not_complete():
    s = snapshot(
        [item(1, [ref("Анна", 10)], [10])], {10: "delivered"}, comments={(10, "t1"): "Комментарий"}
    )
    assert s["counters"]["answered_assignments"] == 0
    assert s["counters"]["recipients_by_status"]["partially_answered"] == 1
    assert "комментарий без статуса" in visible_text(render_summary_rich(s))


@pytest.mark.parametrize("delivery", ["prepared", "not_delivered", "delivery_unknown"])
def test_delivery_distinct(delivery):
    s = snapshot([item(1, [ref("Анна", 10)], [10])], {10: delivery})
    assert s["counters"]["delivered_assignments"] == 0
    assert s["rows"][0]["status_code"] == ("not_polled" if delivery == "prepared" else delivery)


def test_no_duplicate_pairs_and_stable_order():
    a = item(1, [ref("Анна", 10), ref("Анна", 10)], [10, 10])
    s = snapshot([a, copy.deepcopy(a)], {10: "delivered"}, {(10, "t1"): {"status": "done"}})
    assert len(s["rows"]) == 1
    assert s["counters"]["assignments"] == 1
    assert render_summary_rich(s) == render_summary_rich(s)


def test_same_display_name_distinct_people():
    s = snapshot(
        [item(1, [ref("Саша", 10), ref("Саша", 20)], [10, 20])],
        {10: "delivered", 20: "delivered"},
        {(10, "t1"): {"status": "done"}},
    )
    assert len(s["rows"]) == 2
    assert s["counters"]["delivered_assignments"] == 2


def test_unmapped_native_not_invented_as_extra_human():
    s = snapshot([item(1, [ref("Анна", 10), ref(None)], [10])], {10: "delivered"})
    assert len(s["rows"]) == 1


def test_missing_native_name_is_not_unassigned():
    s = snapshot([item(1, [ref(None)], code="UNRESOLVED")], {})
    assert s["rows"][0]["status_code"] == "not_polled"


def test_no_leak_in_visible_blocks():
    s = snapshot([item(1, [ref("Анна", 123456789)], [123456789])], {123456789: "delivered"})
    payload = json.dumps(render_summary_rich(s), ensure_ascii=False)
    assert "123456789" not in payload and "t1" not in payload and "person_key" not in payload


def test_long_comment_not_truncated():
    txt = "Длинный комментарий " * 450
    s = snapshot(
        [item(1, [ref("Анна", 10)], [10])],
        {10: "delivered"},
        {(10, "t1"): {"status": "done", "comment": txt}},
    )
    message = render_summary_rich(s)
    assert txt in visible_text(message)
    assert not exceeds_limits(message)


def test_oversize_explicit_not_clipped():
    m = rich([para("a" * 32769)])
    assert exceeds_limits(m)
    assert len(visible_text(m)) == 32769


@pytest.mark.parametrize(
    "url",
    [
        "http://ru.yougile.com/team/demo/#DEMO-1",
        "https://evil.example/team/demo/#DEMO-1",
        "https://ru.yougile.com/team/demo/#DEMO-2",
        "https://ru.yougile.com@evil.example/team/demo/#DEMO-1",
    ],
)
def test_bad_link_not_clickable(url):
    assert title_link("Задача", url, "DEMO-1")["type"] == "bold"


def test_valid_link():
    assert (
        title_link("Задача", "https://ru.yougile.com/team/demo/#DEMO-1", "DEMO-1")["type"] == "url"
    )


def test_native_duties_and_lossless_details():
    def b(kind, text):
        return SimpleNamespace(kind=kind, text=text)

    blocks = _duty_blocks(
        [
            b("checklist", "- [ ] Пункт 1"),
            b("checklist", "- [x] Проверка дежурства:"),
            b("paragraph", "*Рекомендация*"),
            b("paragraph", "Зона — Анна"),
            b("checklist", "- [x] Пункт 3"),
            b("paragraph", "**Теремок:**"),
            b("table", "| | |\n| --- | --- |\n| Комната | Борис |"),
        ]
    )
    assert len(blocks) == 3 and all(x["type"] == "details" and not x.get("is_open") for x in blocks)
    items = blocks[0]["blocks"][0]["items"]
    assert (
        len(items) == 3
        and items[0]["has_checkbox"]
        and not items[0].get("is_checked")
        and items[1]["is_checked"]
    )
    assert blocks[2]["blocks"][-1]["type"] == "table"
    text = visible_text(blocks)
    for t in [
        "Пункт 1",
        "Проверка дежурства",
        "Рекомендация",
        "Зона — Анна",
        "Пункт 3",
        "Теремок",
        "Комната",
        "Борис",
    ]:
        assert t in text


def test_complex_table_preserved_verbatim():
    raw = "| A | B |\n| --- | --- |\n| a |"
    assert _table(raw) == [para(raw)]


def test_nested_blocks_count():
    assert block_count([details("Детали", [para("a"), para("b")])]) == 3
    assert exceeds_limits(rich([details("Детали", [para("a")] * 500)]))
