"""0.2.4 acceptance: native formats, counters, multipart delivery, API failures."""

from __future__ import annotations

import json

import pytest

from commune_secretary.publication_blocks import visible_text
from commune_secretary.publication_delivery import valid_message
from commune_secretary.surveys.publication import (
    build_snapshot,
    render_summary_messages,
    render_summary_rich,
)
from commune_secretary.yougile.models import MeetingPage
from tests.fake_env import TelegramError
from tests.test_yougile_pilot import (
    CHAT,
    THREAD,
    FakeSource,
    make_pilot,
    msk,
)

PAGE_HEADER = (
    "Ведущий собрания: Вед\nПрисутствуют: Участ\n"
    "Начало собрания: 21:52\nКонец собрания: 00:30\n\n---\n\n"
)


def _page(body: str) -> MeetingPage:
    return MeetingPage(
        page_uuid="p-024-acc", title="Собрание 22.12.2026", content_markdown=PAGE_HEADER + body
    )


def _ref(name, tid=None):
    return {
        "raw_name": name,
        "member_tg_id": tid,
        "member_display_name": "TG profile" if tid else None,
        "status": "resolved" if tid else "not_registered",
    }


def _item(n, refs, eligible=(), url=None):
    return {
        "task_uuid": f"t{n}",
        "public_id": f"DEMO-{n}",
        "title": f"Задача {n}",
        "url": url if url is not None else f"https://ru.yougile.com/team/example/#DEMO-{n}",
        "assignees": refs,
        "assignments": [{"tg_user_id": tid, "delivery_eligible": True} for tid in eligible],
        "merge_code": "RESOLVED",
    }


def _snapshot(items, delivered, answers=None, comments=None, team_base=None):
    ready = {}
    for item in items:
        for a in item["assignments"]:
            if a["delivery_eligible"]:
                ready.setdefault(a["tg_user_id"], []).append({"task_uuid": item["task_uuid"]})
    plan = {
        "items": items,
        "ready_recipients": [{"tg_user_id": tid, "items": values} for tid, values in ready.items()],
        "checksum": "synthetic",
    }
    return build_snapshot(
        plan,
        delivered,
        answers or {},
        comments or {},
        cycle_date="2026-12-22",
        frozen_at="2026-12-22T18:30:00+00:00",
        frozen_at_msk="2026-12-22T21:30:00+03:00",
        team_base=team_base,
    )


def _rich_messages(api, chat=CHAT):
    return [
        c for c in api.calls if c.method == "sendRichMessage" and c.payload.get("chat_id") == chat
    ]


def test_024_unknown_delivery_status_is_visible_but_not_answer():
    s = _snapshot(
        [_item(1, [_ref("Аня", 10)], [10])],
        {10: "delivery_unknown"},
        {(10, "t1"): {"status": "blocked", "comment": "есть препятствие"}},
    )
    row = s["rows"][0]
    assert row["status_code"] == "delivery_unknown"
    assert row["status_label"] == "Есть препятствие"
    assert s["counters"]["answered_assignments"] == 0
    assert s["counters"]["delivered_assignments"] == 0
    text = visible_text(render_summary_rich(s))
    assert "Есть препятствие · доставка не подтверждена" in text
    assert "Ответы получены" not in text
    assert "Не удалось опросить" in text


def test_024_summary_links_only_from_verified_config():
    # A foreign URL in the old plan must not win over a verified team base.
    bad_url = "https://evil.example/team/x/#DEMO-1"
    s = _snapshot(
        [_item(1, [_ref("Аня", 10)], [10], url=bad_url)],
        {10: "delivered"},
        team_base="https://ru.yougile.com/team/example/",
    )
    blob = json.dumps(render_summary_rich(s), ensure_ascii=False)
    assert "evil.example" not in blob
    assert "https://ru.yougile.com/team/example/#DEMO-1" in blob
    # Invalid verified config + foreign plan URL yields a label with public ID,
    # never a clickable invented/foreign link.
    s2 = _snapshot(
        [_item(1, [_ref("Аня", 10)], [10], url=bad_url)],
        {10: "delivered"},
        team_base="https://evil.example/team/x/",
    )
    blob2 = json.dumps(render_summary_rich(s2), ensure_ascii=False)
    assert "evil.example" not in blob2
    assert '"url"' not in blob2
    assert "DEMO-1" in visible_text(render_summary_rich(s2))


def test_024_summary_multipart_is_valid_lossless_and_minimal():
    s = _snapshot(
        [_item(1, [_ref("Аня", 10)], [10])],
        {10: "delivered"},
        {(10, "t1"): {"status": "blocked", "comment": "x" * 70000}},
    )
    parts = render_summary_messages(s)
    assert len(parts) == 3
    assert all(valid_message(p) for p in parts)
    assert sum(visible_text(p).count("x") for p in parts) == 70000
    assert "Поручения к собранию — продолжение 2 из 3" in visible_text(parts[1])


@pytest.mark.asyncio
async def test_024_summary_multipart_pilot_delivery_and_restart(tmp_path):
    from tests.test_yougile_pilot import msk

    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    await p._freeze_summary(msk(2026, 12, 22, 21, 30))
    snap = json.loads(p._cycle_row()["summary_snapshot"])
    # Replace frozen test snapshot with an oversized synthetic one (same schema).
    snap["rows"][0]["comment"] = "x" * 70000
    snap["rows"][0]["status_code"] = "partially_answered"
    snap["rows"][0]["status_label"] = None
    parts = render_summary_messages(snap)
    assert len(parts) == 3
    snap["rich_message"] = parts[0]
    snap["rich_messages"] = parts
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_cycles SET summary_snapshot=? WHERE cycle_date=?",
            (json.dumps(snap, ensure_ascii=False), p.cycle_date_str()),
        )
        c.execute("DELETE FROM yougile_delivery WHERE kind='summary'")
    await p.tick(msk(2026, 12, 22, 21, 30))
    sends = _rich_messages(api)
    assert len(sends) == 3
    assert all(c.payload.get("message_thread_id") == THREAD for c in sends)
    assert all(valid_message(c.payload["rich_message"]) for c in sends)
    rows = repo.conn.execute(
        "SELECT state FROM yougile_delivery WHERE kind='summary' AND action_key LIKE '%:part:%'"
    ).fetchall()
    assert len(rows) == 3 and all(r["state"] == "delivered" for r in rows)
    await p.tick(msk(2026, 12, 22, 21, 31))
    assert len(_rich_messages(api)) == 3  # no duplicate on repeat tick


@pytest.mark.asyncio
async def test_024_summary_unknown_after_send_retry_not_automatic(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    await p._freeze_summary(msk(2026, 12, 22, 21, 30))
    api.fail("sendRichMessage", TelegramError(500, "timeout?"))
    await p.tick(msk(2026, 12, 22, 21, 30))
    row = repo.conn.execute("SELECT state FROM yougile_delivery WHERE kind='summary'").fetchone()
    assert row["state"] == "delivery_unknown"
    await p.tick(msk(2026, 12, 22, 21, 31))
    assert _rich_messages(api) == []


@pytest.mark.asyncio
async def test_024_protocol_long_text_splits_and_no_duplicate(tmp_path):
    long_text = "длинная строка " * 5000
    src = FakeSource(pages=[_page("- [ ] Пункт 1\n\n" + long_text + "\n")])
    p, repo, api, *_ = make_pilot(tmp_path, source=src)
    await p.tick(msk(2026, 12, 23, 5, 59))
    assert _rich_messages(api) == []
    await p.tick(msk(2026, 12, 23, 6, 0))
    sends = _rich_messages(api)
    assert len(sends) == 3
    assert all(valid_message(c.payload["rich_message"]) for c in sends)
    blob = "".join(visible_text(c.payload["rich_message"]) for c in sends)
    assert blob.count("длинная") == 5000 and blob.count("строка") == 5000
    assert p._cycle_row()["protocol_state"] == "delivered"
    await p.tick(msk(2026, 12, 23, 6, 1))
    p2 = type(p)(repo, api, p.settings, p.clock, source_factory=lambda: src, config=p.config)
    await p2.tick(msk(2026, 12, 23, 6, 2))
    assert len(_rich_messages(api)) == 3


@pytest.mark.asyncio
async def test_024_protocol_native_blocks_and_wide_table_attachment(tmp_path):
    body = (
        "- [x] Проверка дежурства:\n\n"
        "Рекомендация\nЗона — Участ\n\n"
        "- [ ] Пункт 1\n\n"
        "**Теремок:**\n\n"
        "| | |\n| --- | --- |\n| Комната | Участ |\n"
    )
    src = FakeSource(pages=[_page(body)])
    p, repo, api, *_ = make_pilot(tmp_path, source=src)
    await p.tick(msk(2026, 12, 23, 6, 0))
    sends = _rich_messages(api)
    assert len(sends) == 1
    msg = sends[0].payload["rich_message"]
    assert msg.get("skip_entity_detection") is True
    details = [b for b in msg["blocks"] if b["type"] == "details"]
    assert details and all("is_open" not in b for b in details)
    tables = [
        inner for d in details for inner in d.get("blocks", []) if inner.get("type") == "table"
    ]
    assert tables and tables[0]["cells"][0][0]["text"] == "Комната"
    assert "| --- |" not in visible_text(msg)

    # 21 columns: native table impossible; explicit note + full document attached.
    cols = "| " + " | ".join(f"К{i}" for i in range(21)) + " |"
    sep = "| " + " | ".join("---" for _ in range(21)) + " |"
    row = "| " + " | ".join(f"У{i}" for i in range(21)) + " |"
    src2 = FakeSource(pages=[_page("**Теремок:**\n\n" + cols + "\n" + sep + "\n" + row + "\n")])
    p2, repo2, api2, *_ = make_pilot(tmp_path / "wide", source=src2)
    await p2.tick(msk(2026, 12, 23, 6, 0))
    assert p2._cycle_row()["protocol_state"] == "delivered"
    assert "20 столбцов" in visible_text(_rich_messages(api2)[0].payload["rich_message"])
    docs = [c for c in api2.calls if c.method == "sendDocument"]
    assert len(docs) == 1
    assert docs[0].payload["message_thread_id"] == THREAD
    assert "У20" in docs[0].payload["document"].decode("utf-8")


@pytest.mark.asyncio
async def test_024_protocol_header_missing_times_conflict_and_duration(tmp_path):
    # Cross-midnight duration and explicit absent times/fields.
    src = FakeSource(
        pages=[
            _page(""),
        ]
    )
    p, repo, api, *_ = make_pilot(tmp_path, source=src)
    await p.tick(msk(2026, 12, 23, 6, 0))
    text = visible_text(_rich_messages(api)[0].payload["rich_message"])
    assert "2 ч 38 мин" in text

    # No start/end, host also listed absent -> contradiction visible, no 06:00 end.
    page = "Ведущий собрания: Вед\nПрисутствуют: Вед\nОтсутствовали: Вед\n\n---\n\n"
    src2 = FakeSource(
        pages=[
            MeetingPage(page_uuid="p-024-hdr", title="Собрание 22.12.2026", content_markdown=page)
        ]
    )
    p2, repo2, api2, *_ = make_pilot(tmp_path / "hdr", source=src2)
    await p2.tick(msk(2026, 12, 23, 6, 0))
    msg = _rich_messages(api2)[0].payload["rich_message"]
    text2 = visible_text(msg)
    assert text2.count("не записано") >= 2
    assert "06:00" not in text2 or "технической" in text2
    assert "противоречат" in text2 or "ведущий указан также" in text2


@pytest.mark.asyncio
async def test_024_protocol_400_uses_saved_old_renderer_once(tmp_path):
    src = FakeSource(pages=[_page("")])
    p, repo, api, *_ = make_pilot(tmp_path, source=src)
    api.fail("sendRichMessage", TelegramError(400, "Bad Request: unknown block"))
    await p.tick(msk(2026, 12, 23, 6, 0))
    assert p._cycle_row()["protocol_state"] == "delivered"
    sends = _rich_messages(api)
    assert len(sends) == 1
    # Old renderer is recognizable by its legacy heading spelling.
    assert "СОБРАНИЕ КОММУНЫ" in visible_text(sends[0].payload["rich_message"])
    rows = {
        r["action_key"]: r["state"]
        for r in repo.conn.execute("SELECT action_key, state FROM yougile_delivery")
    }
    assert any(k.endswith(":fallback") and v == "delivered" for k, v in rows.items())
    # Restart/repeat must not resend either format.
    p2 = type(p)(repo, api, p.settings, p.clock, source_factory=lambda: src, config=p.config)
    await p2.tick(msk(2026, 12, 23, 6, 1))
    assert len(_rich_messages(api)) == 1


@pytest.mark.asyncio
async def test_024_protocol_429_retries_and_500_unknown_does_not_retry(tmp_path):
    src = FakeSource(pages=[_page("")])
    p, repo, api, *_ = make_pilot(tmp_path, source=src)
    api.fail("sendRichMessage", TelegramError(429, "retry_after 5"))
    await p.tick(msk(2026, 12, 23, 6, 0))
    assert p._cycle_row()["protocol_state"] == "ready"
    assert _rich_messages(api) == []
    await p.tick(msk(2026, 12, 23, 6, 0, 10))
    assert p._cycle_row()["protocol_state"] == "delivered"
    assert len(_rich_messages(api)) == 1

    # 500 -> delivery_unknown, never automatically repeated.
    src2 = FakeSource(pages=[_page("")])
    p2, repo2, api2, *_ = make_pilot(tmp_path / "unknown", source=src2)
    api2.fail("sendRichMessage", TelegramError(500, "internal"))
    await p2.tick(msk(2026, 12, 23, 6, 0))
    assert p2._cycle_row()["protocol_state"] == "delivery_unknown"
    await p2.tick(msk(2026, 12, 23, 6, 1))
    assert _rich_messages(api2) == []
    assert p2._cycle_row()["protocol_state"] == "delivery_unknown"


@pytest.mark.asyncio
async def test_024_protocol_attachment_failure_is_not_duplicated(tmp_path):
    cols = "| " + " | ".join(f"К{i}" for i in range(21)) + " |"
    sep = "| " + " | ".join("---" for _ in range(21)) + " |"
    row = "| " + " | ".join(f"У{i}" for i in range(21)) + " |"
    src = FakeSource(pages=[_page("**Теремок:**\n\n" + cols + "\n" + sep + "\n" + row + "\n")])
    p, repo, api, *_ = make_pilot(tmp_path, source=src)
    api.fail("sendDocument", TelegramError(500, "timeout"))
    await p.tick(msk(2026, 12, 23, 6, 0))
    assert len(_rich_messages(api)) == 1
    assert p._cycle_row()["protocol_state"] == "delivery_unknown"
    await p.tick(msk(2026, 12, 23, 6, 1))
    assert len(_rich_messages(api)) == 1
    assert len([c for c in api.calls if c.method == "sendDocument"]) == 0


def test_024_review_oversized_header_and_minimal_split():
    from commune_secretary.publication_blocks import heading, para
    from commune_secretary.publication_delivery import pack_units

    header = [heading("Заголовок", 1), para("h" * 34000)]
    msgs = pack_units(
        header,
        [{"blocks": [para("тело")], "section": None}],
        None,
        continuation_factory=lambda tag: [heading(f"Заголовок — продолжение {tag}", 1)],
    )
    assert len(msgs) == 2 and all(valid_message(m) for m in msgs)
    assert sum(visible_text(m).count("h") for m in msgs) == 34000

    # 64k comment needs two messages, not three.
    snap = _snapshot(
        [_item(1, [_ref("Аня", 10)], [10])],
        {10: "delivered"},
        {(10, "t1"): {"status": "blocked", "comment": "x" * 64000}},
    )
    parts = render_summary_messages(snap)
    assert len(parts) == 2 and all(valid_message(p) for p in parts)
    assert sum(visible_text(p).count("x") for p in parts) == 64000


def test_024_review_table_order_and_header_capacity():
    from commune_secretary.publication_blocks import heading
    from commune_secretary.publication_delivery import pack_units

    rows = [
        [
            {"text": f"r{i}", "align": "left", "valign": "top"},
            {"text": f"v{i}", "align": "left", "valign": "top"},
        ]
        for i in range(1000)
    ]
    msgs = pack_units(
        [heading("Таблица", 1)],
        [
            {
                "blocks": [
                    {"type": "table", "cells": rows, "is_bordered": True, "is_compact": True}
                ],
                "section": None,
            }
        ],
        None,
        continuation_factory=lambda tag: [heading(f"Таблица — продолжение {tag}", 1)],
    )
    assert all(valid_message(m) for m in msgs)
    seq = []
    for m in msgs:
        for b in m["blocks"]:
            if b.get("type") == "table":
                seq.extend(row[0]["text"] for row in b["cells"])
    assert seq == [f"r{i}" for i in range(1000)]


def test_024_review_conflict_and_unresolved_native_uncertainty():
    conflict = _snapshot(
        [_item(1, [_ref("Аня", 10)], [10])],
        {10: "delivered"},
        {(10, "t1"): {"status": "done"}},
    )
    # Mutate copy after building is not the real path; build a conflict plan.
    from commune_secretary.surveys.publication import build_snapshot

    plan = {
        "items": [
            {
                "task_uuid": "t1",
                "public_id": "DEMO-1",
                "title": "Спорная",
                "assignees": [
                    {**_ref("Аня", 10), "status": "conflicting_assignment"},
                ],
                "assignments": [{"tg_user_id": 10, "delivery_eligible": True}],
                "merge_code": "CONFLICTING_ASSIGNMENT",
            }
        ],
        "ready_recipients": [{"tg_user_id": 10, "items": [{"task_uuid": "t1"}]}],
        "checksum": "x",
    }
    snap = build_snapshot(
        plan,
        {10: "delivered"},
        {},
        {},
        cycle_date="2026-12-22",
        frozen_at="x",
        frozen_at_msk="y",
        team_base="https://ru.yougile.com/team/demo/",
    )
    assert snap["rows"][0]["uncertainty"] == "conflicting_assignment"
    assert "расходятся" in visible_text(render_summary_rich(snap))

    unmapped = _snapshot([_item(1, [_ref("Аня", 10), _ref(None)], [10])], {10: "delivered"})
    assert len(unmapped["rows"]) == 1
    assert "без подтверждённого имени" in visible_text(render_summary_rich(unmapped))
    assert conflict  # silence unused binding in older linters


def test_024_review_agenda_and_uncertain_questions_rendered_once():
    from commune_secretary.meeting.compact_publication import build_compact_rich_parts
    from commune_secretary.meeting.models import (
        Decision,
        DecisionKind,
        Disposition,
        MeetingHeader,
        MeetingModel,
        Membership,
        ProtocolDoc,
        Question,
        QuestionOrigin,
        Section,
        TaskCard,
        TimeBoundaries,
    )

    m = MeetingModel(
        page_uuid="p",
        meeting_date="2026-12-22",
        header=MeetingHeader(meeting_date="2026-12-22"),
        duties=[],
        questions=[
            Question(
                card=TaskCard(
                    task_uuid="a",
                    public_id="DEMO-1",
                    title="Повестка",
                    url="https://ru.yougile.com/team/demo/#DEMO-1",
                ),
                section=Section.OLD_QUESTIONS,
                origin=QuestionOrigin.OLD,
                membership=Membership.AGENDA_ONLY,
                disposition=Disposition.UNKNOWN,
                decision_kind=DecisionKind.CONFIRMED_CURRENT,
                decisions=[
                    Decision(text="Решение из повестки", source_type="page", belongs_to="current"),
                    Decision(
                        text="Старая запись",
                        source_type="comment",
                        belongs_to="historical",
                        recorded_date="24.11",
                    ),
                ],
            ),
            Question(
                card=TaskCard(task_uuid="b", public_id="DEMO-2", title="Неизвестная"),
                section=Section.NEW_QUESTIONS,
                origin=QuestionOrigin.UNKNOWN,
                membership=Membership.CONFIRMED,
                decision_kind=DecisionKind.NOT_RECORDED,
            ),
            Question(
                card=TaskCard(task_uuid="c", public_id="DEMO-3", title="Сомнительная"),
                section=Section.NEW_QUESTIONS,
                origin=QuestionOrigin.NEW,
                membership=Membership.UNCERTAIN,
                decision_kind=DecisionKind.NOT_RECORDED,
            ),
        ],
        boundaries=TimeBoundaries(meeting_date="2026-12-22"),
    )
    doc = ProtocolDoc(meeting=m, generated_from_version="test")
    parts = build_compact_rich_parts(doc, team_base="https://ru.yougile.com/team/demo/")
    text = "\n".join(visible_text(x) for x in parts)
    assert text.count("Повестка") == 1
    assert text.count("Неизвестная") == 1
    assert text.count("Сомнительная") == 1
    assert "В повестке без зафиксированной обработки" in text
    assert "Решение из повестки" in text
    assert "Предыдущая запись (24.11)" in text
    assert "Категория вопроса не подтверждена" in text
    assert "Принадлежность вопроса не подтверждена" in text
    assert "ru.yougile.com/team/demo/#DEMO-1" in json.dumps(parts, ensure_ascii=False)


@pytest.mark.asyncio
async def test_024_review_fallback_429_keeps_retry_then_succeeds(tmp_path):
    from tests.fake_env import FakeApi

    class SeqApi(FakeApi):
        def __init__(self):
            super().__init__()
            self.pending_errors = [
                TelegramError(400, "Bad Request: unknown block"),
                TelegramError(429, "Too Many Requests"),
            ]

        async def send_rich_message(self, *args, **kwargs):
            if self.pending_errors:
                raise self.pending_errors.pop(0)
            return await super().send_rich_message(*args, **kwargs)

    p, repo, _api, *_ = make_pilot(tmp_path, source=FakeSource(pages=[_page("")]))
    api = SeqApi()
    p2 = type(p)(
        repo,
        api,
        p.settings,
        p.clock,
        source_factory=lambda: FakeSource(pages=[_page("")]),
        config=p.config,
    )
    await p2.tick(msk(2026, 12, 23, 6, 0))
    assert p2._cycle_row()["protocol_state"] == "ready"
    await p2.tick(msk(2026, 12, 23, 6, 0, 5))
    assert p2._cycle_row()["protocol_state"] == "ready"  # premature claim != unknown
    await p2.tick(msk(2026, 12, 23, 6, 0, 35))
    assert p2._cycle_row()["protocol_state"] == "delivered"
    assert len(_rich_messages(api)) == 1


@pytest.mark.asyncio
async def test_024_review_fallback_wide_table_delivers_attachment(tmp_path):
    cols = "| " + " | ".join(f"К{i}" for i in range(21)) + " |"
    sep = "| " + " | ".join("---" for _ in range(21)) + " |"
    row = "| " + " | ".join(f"У{i}" for i in range(21)) + " |"
    src = FakeSource(pages=[_page("**Теремок:**\n\n" + cols + "\n" + sep + "\n" + row + "\n")])
    p, repo, api, *_ = make_pilot(tmp_path, source=src)
    api.fail("sendRichMessage", TelegramError(400, "Bad Request: unknown block"))
    await p.tick(msk(2026, 12, 23, 6, 0))
    assert p._cycle_row()["protocol_state"] == "delivered"
    docs = [c for c in api.calls if c.method == "sendDocument"]
    assert len(docs) == 1
    rows = {
        r["action_key"]: r["state"]
        for r in repo.conn.execute("SELECT action_key, state FROM yougile_delivery")
    }
    assert any(k.endswith(":fallback") and v == "delivered" for k, v in rows.items())
    assert any(k.endswith(":attachment") and v == "delivered" for k, v in rows.items())


@pytest.mark.asyncio
async def test_024_review_deadline_checked_after_claim(tmp_path):
    p, repo, api, clock, src, settings = make_pilot(tmp_path, source=FakeSource(pages=[_page("")]))
    orig = p._claim_action

    def claim_then_noon(key, now):
        ok = orig(key, now)
        if ok:
            clock.set(msk(2026, 12, 23, 12, 0, 1))
        return ok

    p._claim_action = claim_then_noon
    await p.tick(msk(2026, 12, 23, 6, 0))
    assert _rich_messages(api) == []
    assert p._cycle_row()["protocol_state"] == "not_delivered"


@pytest.mark.asyncio
async def test_024_review_legacy_delivered_summary_not_republished(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    await p._freeze_summary(msk(2026, 12, 22, 21, 30))
    snap = json.loads(p._cycle_row()["summary_snapshot"])
    snap["rows"][0]["comment"] = "x" * 70000
    # Simulate 0.2.3 frozen snapshot without rich payload and delivered base key.
    snap.pop("rich_message", None)
    snap.pop("rich_messages", None)
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_cycles SET summary_snapshot=? WHERE cycle_date=?",
            (json.dumps(snap, ensure_ascii=False), p.cycle_date_str()),
        )
        c.execute("DELETE FROM yougile_delivery WHERE kind='summary'")
        c.execute(
            "INSERT INTO yougile_delivery(action_key, cycle_date, kind, state, created_at, updated_at)"
            " VALUES(?,?,'summary','delivered','x','x')",
            (f"yougile:{p.cycle_date_str()}:summary:{CHAT}:{THREAD}", p.cycle_date_str()),
        )
    await p.tick(msk(2026, 12, 22, 21, 30))
    assert _rich_messages(api) == []


@pytest.mark.asyncio
async def test_024_review_summary_delivery_log_once_and_no_missed(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    await p._freeze_summary(msk(2026, 12, 22, 21, 30))
    snap = json.loads(p._cycle_row()["summary_snapshot"])
    snap["rows"][0]["comment"] = "x" * 70000
    snap.pop("rich_message", None)
    snap.pop("rich_messages", None)
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_cycles SET summary_snapshot=? WHERE cycle_date=?",
            (json.dumps(snap, ensure_ascii=False), p.cycle_date_str()),
        )
        c.execute("DELETE FROM yougile_delivery WHERE kind='summary'")
    await p.tick(msk(2026, 12, 22, 21, 30))
    assert len(_rich_messages(api)) == 3
    events = repo.conn.execute(
        "SELECT COUNT(*) n FROM event_log WHERE kind='yougile_summary_delivered'"
    ).fetchone()["n"]
    assert events == 1
    await p.tick(msk(2026, 12, 22, 21, 31))
    assert (
        repo.conn.execute(
            "SELECT COUNT(*) n FROM event_log WHERE kind='yougile_summary_delivered'"
        ).fetchone()["n"]
        == 1
    )
    await p.tick(msk(2026, 12, 23, 0, 1))
    assert (
        repo.conn.execute(
            "SELECT COUNT(*) n FROM event_log WHERE kind='yougile_summary_missed'"
        ).fetchone()["n"]
        == 0
    )


@pytest.mark.asyncio
async def test_024_review_fakeapi_validates_dict_richtext():
    from tests.fake_env import FakeApi, TelegramError

    api = FakeApi()
    bad = {"blocks": [{"type": "paragraph", "text": {"type": "bold", "text": "x" * 32769}}]}
    with pytest.raises(TelegramError):
        await api.send_rich_message(CHAT, bad)
    ok = {"blocks": [{"type": "paragraph", "text": {"type": "bold", "text": "ok"}}]}
    assert (await api.send_rich_message(CHAT, ok))["message_id"]


@pytest.mark.asyncio
async def test_024_review2_408_is_ambiguous_no_fallback(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path, source=FakeSource(pages=[_page("")]))
    api.fail("sendRichMessage", TelegramError(408, "Request Timeout"))
    await p.tick(msk(2026, 12, 23, 6, 0))
    assert p._cycle_row()["protocol_state"] == "delivery_unknown"
    assert _rich_messages(api) == []
    rows = repo.conn.execute("SELECT state FROM yougile_delivery WHERE kind='protocol'").fetchall()
    assert len(rows) == 1 and rows[0]["state"] == "delivery_unknown"


def test_024_review2_uuid_not_in_public_summary():
    uuid = "12345678-1234-1234-1234-123456789abc"
    item = _item(1, [_ref(uuid, 10)], [10])
    item["public_id"] = uuid
    item["title"] = uuid
    s = _snapshot([item], {10: "delivered"}, {(10, "t1"): {"status": "done"}})
    blob = json.dumps(render_summary_rich(s), ensure_ascii=False)
    assert uuid not in blob


def test_024_review2_agenda_decisions_in_fallback_and_strict_text():
    from commune_secretary.meeting.models import (
        Decision,
        DecisionKind,
        Disposition,
        MeetingHeader,
        MeetingModel,
        Membership,
        ProtocolDoc,
        Question,
        QuestionOrigin,
        Section,
        TaskCard,
        TimeBoundaries,
    )
    from commune_secretary.meeting.rendering import (
        build_rich_message,
        render_strict_text,
    )

    m = MeetingModel(
        page_uuid="p",
        meeting_date="2026-12-22",
        header=MeetingHeader(meeting_date="2026-12-22"),
        duties=[],
        questions=[
            Question(
                card=TaskCard(
                    task_uuid="a",
                    public_id="DEMO-1",
                    title="Повестка",
                    url="https://ru.yougile.com/team/demo/#DEMO-1",
                ),
                section=Section.OLD_QUESTIONS,
                origin=QuestionOrigin.OLD,
                membership=Membership.AGENDA_ONLY,
                disposition=Disposition.UNKNOWN,
                decision_kind=DecisionKind.CONFIRMED_CURRENT,
                decisions=[
                    Decision(text="Решение из повестки", source_type="page", belongs_to="current"),
                    Decision(
                        text="Старая запись",
                        source_type="comment",
                        belongs_to="historical",
                        recorded_date="24.11",
                    ),
                ],
            )
        ],
        boundaries=TimeBoundaries(meeting_date="2026-12-22"),
    )
    doc = ProtocolDoc(meeting=m, generated_from_version="test")
    strict = render_strict_text(doc)
    old = visible_text(build_rich_message(doc).rich_message)
    for text in (strict, old):
        assert "Решение из повестки" in text
        assert "Старая запись" in text


def test_024_review2_table_row_order_with_huge_cell():
    from commune_secretary.publication_blocks import heading
    from commune_secretary.publication_delivery import pack_units

    header = [
        {"text": "H" * 300, "align": "left", "valign": "top", "is_header": True},
        {"text": "I" * 300, "align": "left", "valign": "top", "is_header": True},
    ]
    first = [
        {"text": "FIRST", "align": "left", "valign": "top"},
        {"text": "x", "align": "left", "valign": "top"},
    ]
    second = [
        {"text": "SECOND" + "x" * 32200, "align": "left", "valign": "top"},
        {"text": "y", "align": "left", "valign": "top"},
    ]
    last = [
        {"text": "LAST", "align": "left", "valign": "top"},
        {"text": "z", "align": "left", "valign": "top"},
    ]
    msgs = pack_units(
        [heading("T", 1)],
        [
            {
                "blocks": [
                    {
                        "type": "table",
                        "cells": [header, first, second, last],
                        "is_bordered": True,
                        "is_compact": True,
                    }
                ],
                "section": None,
            }
        ],
        None,
        continuation_factory=lambda tag: [heading(f"T — {tag}", 1)],
    )
    assert all(valid_message(m) for m in msgs)
    text = "\n".join(visible_text(m) for m in msgs)
    assert text.index("FIRST") < text.index("SECOND") < text.index("LAST")


@pytest.mark.asyncio
async def test_024_review2_botapi_retry_after_parameter_honored():
    import httpx

    from commune_secretary.tg.api import BotApi
    from commune_secretary.tg.api import TelegramError as ApiError

    def handler(request):
        return httpx.Response(
            429,
            json={
                "ok": False,
                "error_code": 429,
                "description": "Too Many Requests: retry after 120",
                "parameters": {"retry_after": 120},
            },
        )

    api = BotApi(
        "x",
        base_url="https://api.test",
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(ApiError) as ei:
        await api.send_message(1, "hi")
    assert ei.value.retry_after == 120
    await api.aclose()


@pytest.mark.asyncio
async def test_024_review2_legacy_prepared_summary_retries_exactly_once(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    await p.tick(msk(2026, 12, 22, 12, 0))
    await p._freeze_summary(msk(2026, 12, 22, 21, 30))
    snap = json.loads(p._cycle_row()["summary_snapshot"])
    snap["rows"][0]["comment"] = "x" * 70000
    snap.pop("rich_message", None)
    snap.pop("rich_messages", None)
    base = f"yougile:{p.cycle_date_str()}:summary:{CHAT}:{THREAD}"
    with repo.tx() as c:
        c.execute(
            "UPDATE yougile_cycles SET summary_snapshot=? WHERE cycle_date=?",
            (json.dumps(snap, ensure_ascii=False), p.cycle_date_str()),
        )
        c.execute("DELETE FROM yougile_delivery WHERE kind='summary'")
        c.execute(
            "INSERT INTO yougile_delivery(action_key, cycle_date, kind, state, created_at, updated_at)"
            " VALUES(?,?,'summary','prepared','x','x')",
            (base, p.cycle_date_str()),
        )
    await p.tick(msk(2026, 12, 22, 21, 30))
    sends = _rich_messages(api)
    assert len(sends) == 3
    rows = {
        r["action_key"]: r["state"]
        for r in repo.conn.execute(
            "SELECT action_key, state FROM yougile_delivery WHERE kind='summary'"
        )
    }
    assert rows[base] == "delivered"
    assert len([k for k, v in rows.items() if k.endswith(":part:2:3") and v == "delivered"]) == 1
    await p.tick(msk(2026, 12, 22, 21, 31))
    assert len(_rich_messages(api)) == 3


def test_024_review2_split_card_attribution_and_title_once_per_part():
    s = _snapshot(
        [_item(1, [_ref("Аня", 10), _ref("Боря", 20)], [10, 20])],
        {10: "delivered", 20: "delivered"},
        {(10, "t1"): {"status": "blocked", "comment": "x" * 64000}, (20, "t1"): {"status": "done"}},
    )
    parts = render_summary_messages(s)
    assert len(parts) >= 2 and all(valid_message(p) for p in parts)
    for part in parts:
        text = visible_text(part)
        assert text.count("Задача 1") <= 1
    with_comment = [visible_text(p) for p in parts if "xxxx" in visible_text(p)]
    assert len(with_comment) == 2
    for text in with_comment:
        assert "Задача 1" in text and "Аня" in text


@pytest.mark.asyncio
async def test_024_review2_fallback_payload_frozen_across_retry(tmp_path):
    from tests.fake_env import FakeApi

    class SeqApi(FakeApi):
        def __init__(self):
            super().__init__()
            self.pending_errors = [
                TelegramError(400, "Bad Request: unknown block"),
                TelegramError(429, "retry_after 5"),
            ]

        async def send_rich_message(self, *args, **kwargs):
            if self.pending_errors:
                raise self.pending_errors.pop(0)
            return await super().send_rich_message(*args, **kwargs)

    p, repo, _api, *_ = make_pilot(tmp_path, source=FakeSource(pages=[_page("")]))
    api = SeqApi()
    p2 = type(p)(
        repo,
        api,
        p.settings,
        p.clock,
        source_factory=lambda: FakeSource(pages=[_page("")]),
        config=p.config,
    )
    await p2.tick(msk(2026, 12, 23, 6, 0))
    assert p2._cycle_row()["protocol_state"] == "ready"
    (p2._art_dir() / "protocol.fallback.rich.json").write_text(
        json.dumps(
            {"blocks": [{"type": "paragraph", "text": "REPLACED"}], "skip_entity_detection": True}
        ),
        encoding="utf-8",
    )
    await p2.tick(msk(2026, 12, 23, 6, 0, 35))
    assert p2._cycle_row()["protocol_state"] == "delivered"
    msg = _rich_messages(api)[0].payload["rich_message"]
    assert "СОБРАНИЕ КОММУНЫ" in visible_text(msg)
    assert "REPLACED" not in visible_text(msg)


@pytest.mark.asyncio
async def test_024_review2_nested_validation_and_checkbox_contract():
    from tests.fake_env import FakeApi, TelegramError

    api = FakeApi()
    details_long = {
        "blocks": [
            {
                "type": "details",
                "summary": "d",
                "blocks": [{"type": "paragraph", "text": {"type": "bold", "text": "x" * 33000}}],
            }
        ]
    }
    with pytest.raises(TelegramError):
        await api.send_rich_message(CHAT, details_long)
    bad_dict = {
        "blocks": [
            {"type": "details", "summary": "d", "blocks": {"type": "paragraph", "text": "x"}}
        ]
    }
    with pytest.raises(TelegramError):
        await api.send_rich_message(CHAT, bad_dict)
    bad_checkbox = {
        "blocks": [
            {
                "type": "list",
                "items": [{"blocks": [{"type": "paragraph", "text": "x"}], "has_checkbox": False}],
            }
        ]
    }
    with pytest.raises(TelegramError):
        await api.send_rich_message(CHAT, bad_checkbox)


def test_024_review3_candidate_decision_not_confirmed():
    from commune_secretary.meeting.models import (
        Decision,
        DecisionKind,
        Disposition,
        MeetingHeader,
        MeetingModel,
        Membership,
        ProtocolDoc,
        Question,
        QuestionOrigin,
        Section,
        TaskCard,
        TimeBoundaries,
    )
    from commune_secretary.meeting.rendering import (
        build_rich_message,
        render_strict_text,
    )

    m = MeetingModel(
        page_uuid="p",
        meeting_date="2026-12-22",
        header=MeetingHeader(meeting_date="2026-12-22"),
        duties=[],
        questions=[
            Question(
                card=TaskCard(task_uuid="a", public_id="DEMO-1", title="Карточка"),
                section=Section.NEW_QUESTIONS,
                origin=QuestionOrigin.NEW,
                membership=Membership.CONFIRMED,
                disposition=Disposition.IN_PROGRESS,
                decision_kind=DecisionKind.CONFIRMED_CURRENT,
                decisions=[
                    Decision(
                        text="Подтверждённое",
                        source_type="description",
                        belongs_to="current",
                        kind=DecisionKind.CONFIRMED_CURRENT,
                    ),
                    Decision(
                        text="Кандидат",
                        source_type="description",
                        belongs_to="current",
                        kind=DecisionKind.CANDIDATE_CURRENT,
                    ),
                ],
            )
        ],
        boundaries=TimeBoundaries(meeting_date="2026-12-22"),
    )
    doc = ProtocolDoc(meeting=m, generated_from_version="test")
    for text in (render_strict_text(doc), visible_text(build_rich_message(doc).rich_message)):
        assert "Решение: Подтверждённое" in text
        assert "Запись в карточке (датировка не подтверждена): Кандидат" in text
        assert "Решение: Кандидат" not in text


def test_024_review3_pair_delivery_counters_after_failed_update():
    plan = {
        "items": [
            {
                "task_uuid": "t1",
                "public_id": "DEMO-1",
                "title": "T1",
                "assignees": [_ref("Аня", 10)],
                "assignments": [{"tg_user_id": 10, "delivery_eligible": True}],
                "merge_code": "RESOLVED",
            },
            {
                "task_uuid": "t2",
                "public_id": "DEMO-2",
                "title": "T2",
                "assignees": [_ref("Аня", 10)],
                "assignments": [{"tg_user_id": 10, "delivery_eligible": True}],
                "merge_code": "RESOLVED",
            },
        ],
        "ready_recipients": [
            {"tg_user_id": 10, "items": [{"task_uuid": "t1"}, {"task_uuid": "t2"}]}
        ],
        "checksum": "x",
    }
    snap = build_snapshot(
        plan,
        {10: "delivered"},
        {(10, "t1"): {"status": "blocked"}},
        {},
        pair_deliveries={(10, "t1"): "delivered", (10, "t2"): "not_delivered"},
        cycle_date="2026-12-22",
        frozen_at="x",
        frozen_at_msk="y",
    )
    rows = {r["task_uuid"]: r for r in snap["rows"]}
    assert rows["t1"]["delivery"] == "delivered"
    assert rows["t2"]["delivery"] == "not_delivered"
    assert snap["counters"]["delivered_assignments"] == 1
    assert snap["counters"]["answered_assignments"] == 1
    assert snap["counters"]["recipients_by_status"]["answered"] == 1
    text = visible_text(render_summary_rich(snap))
    assert "1 ответ из 1 доставленных назначений" in text


def test_024_review3_table_headers_preserved_in_multipart():
    from commune_secretary.meeting.compact_publication import _table
    from commune_secretary.publication_blocks import heading, para
    from commune_secretary.publication_delivery import pack_units

    checklist = []
    for i in range(243):
        checklist.append(para(f"Пункт {i}"))
    inner = [para("Теремок:"), *_table("| ROOM | NAME |\n| --- | --- |\n| A | B |\n| C | D |")]
    blocks = [
        {
            "type": "details",
            "summary": "Чек-лист",
            "blocks": [
                {
                    "type": "list",
                    "items": [
                        {"blocks": [para(f"Пункт {i}")], "has_checkbox": True} for i in range(243)
                    ],
                }
            ],
        },
        {"type": "details", "summary": "Теремок", "blocks": inner},
    ]
    msgs = pack_units(
        [heading("Собрание коммуны", 1), para("22 декабря 2026")],
        [{"blocks": [b], "section": None} for b in blocks],
        None,
        continuation_factory=lambda tag: [heading("Собрание коммуны — продолжение " + tag, 1)],
    )
    assert all(valid_message(m) for m in msgs)
    text = "\n".join(visible_text(m) for m in msgs)
    assert "ROOM" in text and "NAME" in text
    assert text.index("ROOM") < text.index("A") < text.index("C")


def test_024_review3_tg_prefix_and_numeric_uuid_sanitized():
    item = _item(1, [_ref("tg:123456789", 10)], [10])
    item["public_id"] = "12345678-1234-4234-8234-123456789012"
    item["title"] = "12345678-1234-4234-8234-123456789012"
    s = _snapshot([item], {10: "delivered"}, {(10, "t1"): {"status": "done"}})
    blob = json.dumps(render_summary_rich(s), ensure_ascii=False)
    assert "123456789" not in blob
    assert "12345678-1234-4234-8234-123456789012" not in blob


def test_024_review3_agenda_continuation_keeps_qualification():
    from commune_secretary.meeting.compact_publication import build_compact_rich_parts
    from commune_secretary.meeting.models import (
        Decision,
        DecisionKind,
        Disposition,
        MeetingHeader,
        MeetingModel,
        Membership,
        ProtocolDoc,
        Question,
        QuestionOrigin,
        Section,
        TaskCard,
        TimeBoundaries,
    )

    m = MeetingModel(
        page_uuid="p",
        meeting_date="2026-12-22",
        header=MeetingHeader(meeting_date="2026-12-22"),
        duties=[],
        questions=[
            Question(
                card=TaskCard(task_uuid="a", public_id="DEMO-1", title="Длинная повестка"),
                section=Section.OLD_QUESTIONS,
                origin=QuestionOrigin.OLD,
                membership=Membership.AGENDA_ONLY,
                disposition=Disposition.UNKNOWN,
                decision_kind=DecisionKind.CANDIDATE_CURRENT,
                decisions=[
                    Decision(
                        text="x" * 50000,
                        source_type="description",
                        belongs_to="current",
                        kind=DecisionKind.CANDIDATE_CURRENT,
                    )
                ],
            )
        ],
        boundaries=TimeBoundaries(meeting_date="2026-12-22"),
    )
    parts = build_compact_rich_parts(ProtocolDoc(meeting=m, generated_from_version="test"))
    assert len(parts) >= 2 and all(valid_message(p) for p in parts)
    second = visible_text(parts[1])
    assert "В повестке без зафиксированной обработки" in second
    assert "датировка не подтверждена" in second


def test_024_review3_fallback_literal_and_no_uncertain_duplicates():
    from commune_secretary.meeting.models import (
        Decision,
        DecisionKind,
        MeetingHeader,
        MeetingModel,
        Membership,
        ProtocolDoc,
        Question,
        QuestionOrigin,
        Section,
        TaskCard,
        TimeBoundaries,
    )
    from commune_secretary.meeting.rendering import build_rich_message

    m = MeetingModel(
        page_uuid="p",
        meeting_date="2026-12-22",
        header=MeetingHeader(meeting_date="2026-12-22"),
        duties=[],
        questions=[
            Question(
                card=TaskCard(task_uuid="a", public_id="DEMO-1", title="A & B"),
                section=Section.NEW_QUESTIONS,
                origin=QuestionOrigin.UNKNOWN,
                membership=Membership.UNCERTAIN,
                decision_kind=DecisionKind.CANDIDATE_CURRENT,
                decisions=[
                    Decision(
                        text="Запись & решение",
                        source_type="description",
                        belongs_to="current",
                        kind=DecisionKind.CANDIDATE_CURRENT,
                    )
                ],
            )
        ],
        boundaries=TimeBoundaries(meeting_date="2026-12-22"),
    )
    text = visible_text(
        build_rich_message(ProtocolDoc(meeting=m, generated_from_version="t")).rich_message
    )
    assert text.count("A & B") == 1
    assert "&amp;" not in text
    assert text.count("Запись & решение") == 1
    assert "Категория не подтверждена" in text
    assert "Не удалось подтвердить принадлежность" in text


def test_024_review4_candidate_continuation_not_labeled_confirmed():
    from commune_secretary.meeting.compact_publication import build_compact_rich_parts
    from commune_secretary.meeting.models import (
        Decision,
        DecisionKind,
        Disposition,
        MeetingHeader,
        MeetingModel,
        Membership,
        ProtocolDoc,
        Question,
        QuestionOrigin,
        Section,
        TaskCard,
        TimeBoundaries,
    )

    m = MeetingModel(
        page_uuid="p",
        meeting_date="2026-12-15",
        header=MeetingHeader(meeting_date="2026-12-15"),
        duties=[],
        questions=[
            Question(
                card=TaskCard(task_uuid="a", public_id="DEMO-1", title="Карточка"),
                section=Section.NEW_QUESTIONS,
                origin=QuestionOrigin.NEW,
                membership=Membership.CONFIRMED,
                disposition=Disposition.IN_PROGRESS,
                decision_kind=DecisionKind.CONFIRMED_CURRENT,
                decisions=[
                    Decision(
                        text="Принято",
                        source_type="description",
                        belongs_to="current",
                        recorded_date="15.12",
                        kind=DecisionKind.CONFIRMED_CURRENT,
                    ),
                    Decision(
                        text="А" * 39000 + "\nНеутверждено",
                        source_type="description",
                        belongs_to="current",
                        kind=DecisionKind.CANDIDATE_CURRENT,
                    ),
                ],
            )
        ],
        boundaries=TimeBoundaries(meeting_date="2026-12-15"),
    )
    parts = build_compact_rich_parts(ProtocolDoc(meeting=m, generated_from_version="test"))
    assert len(parts) >= 2 and all(valid_message(p) for p in parts)
    with_candidate = [visible_text(p) for p in parts if "Неутверждено" in visible_text(p)]
    assert with_candidate
    # Continuation carrying the candidate quote must identify it as candidate
    # and must not repeat the unrelated confirmed label.
    last = with_candidate[-1]
    assert "Запись в карточке (датировка не подтверждена)" in last
    assert "Решение:" not in last


def test_024_review4_table_header_with_paragraph_under_last_item():
    from types import SimpleNamespace

    from commune_secretary.meeting.compact_publication import _duty_blocks
    from commune_secretary.publication_blocks import visible_text
    from commune_secretary.publication_delivery import pack_units, valid_message

    lines = [f"- [ ] Пункт {i}" for i in range(242)]
    lines.append("- [ ] Пункт 242")
    blocks = [SimpleNamespace(kind="checklist", text=t) for t in lines]
    # Associated paragraph under the last checklist item.
    blocks.append(SimpleNamespace(kind="paragraph", text="Связанный абзац"))
    blocks.append(SimpleNamespace(kind="paragraph", text="**Теремок:**"))
    blocks.append(
        SimpleNamespace(
            kind="table",
            text="| ROOM | NAME |\n| --- | --- |\n| A | B |\n| C | D |",
        )
    )
    duties = _duty_blocks(blocks)
    units = [{"blocks": [d], "section": None} for d in duties]
    msgs = pack_units(
        [{"type": "heading", "text": "Собрание", "size": 1}],
        units,
        None,
        continuation_factory=lambda tag: [{"type": "heading", "text": "Прод " + tag, "size": 1}],
    )
    assert all(valid_message(m) for m in msgs)
    text = "\n".join(visible_text(m) for m in msgs)
    assert "ROOM" in text and "NAME" in text
    assert "A | B" in text and "C | D" in text


@pytest.mark.asyncio
async def test_024_review4_answer_after_failed_update_proves_pair_delivery(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    u = 5103
    item1 = {"task_uuid": "t1", "public_id": "T-1", "title": "T1"}
    item2 = {"task_uuid": "t2", "public_id": "T-2", "title": "T2"}
    with repo.tx() as c:
        c.execute(
            "INSERT INTO yougile_polls(cycle_date,tg_user_id,version,items_json,state,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (p.cycle_date_str(), u, 1, json.dumps([item1]), "delivered", "x", "x"),
        )
        c.execute(
            "INSERT INTO yougile_polls(cycle_date,tg_user_id,version,items_json,state,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (p.cycle_date_str(), u, 2, json.dumps([item1, item2]), "delivered", "x", "x"),
        )
        c.execute(
            "INSERT OR REPLACE INTO yougile_answers(cycle_date,plan_version,tg_user_id,task_uuid,status,"
            "comment,answered_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (p.cycle_date_str(), 2, u, "t1", "done", None, "x", "x"),
        )
        c.execute(
            "INSERT OR REPLACE INTO yougile_answers(cycle_date,plan_version,tg_user_id,task_uuid,status,"
            "comment,answered_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (p.cycle_date_str(), 2, u, "t2", "done", None, "x", "x"),
        )
        c.execute(
            "INSERT INTO yougile_delivery(action_key,cycle_date,kind,tg_user_id,state,created_at,updated_at)"
            " VALUES(?,?, 'survey_update',?,'not_delivered','x','x')",
            (f"yougile:{p.cycle_date_str()}:survey_update:{u}:v2", p.cycle_date_str(), u),
        )
        c.execute(
            "INSERT INTO yougile_delivery(action_key,cycle_date,kind,tg_user_id,state,created_at,updated_at)"
            " VALUES(?,?, 'survey',?,'delivered','x','x')",
            (f"yougile:{p.cycle_date_str()}:survey:{u}", p.cycle_date_str(), u),
        )
    plan = {
        "plan_version": 2,
        "ready_recipients": [
            {"tg_user_id": u, "items": [{"task_uuid": "t1"}, {"task_uuid": "t2"}]}
        ],
    }
    states = p._pair_delivery_states(2, plan)
    assert states[(u, "t1")] == "delivered"
    assert states[(u, "t2")] == "delivered"


def test_024_review4_technical_ids_in_protocol_outputs():
    from commune_secretary.meeting.models import (
        MeetingHeader,
        MeetingModel,
        Membership,
        ProtocolDoc,
        Question,
        QuestionOrigin,
        Section,
        TaskCard,
        TimeBoundaries,
    )
    from commune_secretary.meeting.rendering import (
        _card_label,
        _link_or_id,
        build_rich_message,
        render_strict_text,
    )
    from commune_secretary.yougile.links import task_url

    uuid_pid = "ABCD1234-1234-4234-8234-123456789012"
    assert task_url("https://ru.yougile.com/team/demo/", uuid_pid) is None
    assert task_url("https://ru.yougile.com/team/demo/", "tg:123456789") is None
    m = MeetingModel(
        page_uuid="p",
        meeting_date="2026-12-22",
        header=MeetingHeader(meeting_date="2026-12-22"),
        duties=[],
        questions=[
            Question(
                card=TaskCard(task_uuid="a", public_id=uuid_pid, title=""),
                section=Section.NEW_QUESTIONS,
                origin=QuestionOrigin.NEW,
                membership=Membership.CONFIRMED,
            )
        ],
        boundaries=TimeBoundaries(meeting_date="2026-12-22"),
    )
    assert _card_label(m.questions[0].card) == "Карточка недоступна (идентификатор источника скрыт)"
    assert uuid_pid not in _link_or_id(m.questions[0].card)
    doc = ProtocolDoc(meeting=m, generated_from_version="test")
    blob = json.dumps(
        build_rich_message(doc).rich_message, ensure_ascii=False
    ) + render_strict_text(doc)
    assert uuid_pid not in blob
    assert "Карточка недоступна" in blob


def test_024_review4_fallback_sectioned_uncertain_warns_once():
    from commune_secretary.meeting.models import (
        Decision,
        DecisionKind,
        Disposition,
        MeetingHeader,
        MeetingModel,
        Membership,
        ProtocolDoc,
        Question,
        QuestionOrigin,
        Section,
        TaskCard,
        TimeBoundaries,
    )
    from commune_secretary.meeting.rendering import build_rich_message

    m = MeetingModel(
        page_uuid="p",
        meeting_date="2026-12-22",
        header=MeetingHeader(meeting_date="2026-12-22"),
        duties=[],
        questions=[
            Question(
                card=TaskCard(task_uuid="a", public_id="DEMO-1", title="Спорная"),
                section=Section.NEW_QUESTIONS,
                origin=QuestionOrigin.NEW,
                membership=Membership.UNCERTAIN,
                decision_kind=DecisionKind.CANDIDATE_CURRENT,
                disposition=Disposition.IN_PROGRESS,
                decisions=[
                    Decision(
                        text="Запись",
                        source_type="description",
                        belongs_to="current",
                        kind=DecisionKind.CANDIDATE_CURRENT,
                    )
                ],
            )
        ],
        boundaries=TimeBoundaries(meeting_date="2026-12-22"),
    )
    text = visible_text(
        build_rich_message(ProtocolDoc(meeting=m, generated_from_version="t")).rich_message
    )
    assert text.count("Спорная") == 1
    assert text.count("Запись в карточке (датировка не подтверждена)") == 1
    assert "Не удалось подтвердить принадлежность" in text


@pytest.mark.asyncio
async def test_024_review5_unknown_update_not_overridden_by_answer(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    u = 5103
    item1 = {"task_uuid": "t1", "public_id": "T-1", "title": "T1"}
    item2 = {"task_uuid": "t2", "public_id": "T-2", "title": "T2"}
    with repo.tx() as c:
        for version, items in ((1, [item1]), (2, [item1, item2])):
            c.execute(
                "INSERT INTO yougile_polls(cycle_date,tg_user_id,version,items_json,state,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (p.cycle_date_str(), u, version, json.dumps(items), "delivered", "x", "x"),
            )
        c.execute(
            "INSERT INTO yougile_delivery(action_key,cycle_date,kind,tg_user_id,state,created_at,updated_at)"
            " VALUES(?,?, 'survey',?,'delivered','x','x')",
            (f"yougile:{p.cycle_date_str()}:survey:{u}", p.cycle_date_str(), u),
        )
        c.execute(
            "INSERT INTO yougile_delivery(action_key,cycle_date,kind,tg_user_id,state,created_at,updated_at)"
            " VALUES(?,?, 'survey_update',?,'delivery_unknown','x','x')",
            (f"yougile:{p.cycle_date_str()}:survey_update:{u}:v2", p.cycle_date_str(), u),
        )
        c.execute(
            "INSERT OR REPLACE INTO yougile_answers(cycle_date,plan_version,tg_user_id,task_uuid,status,"
            "comment,answered_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (p.cycle_date_str(), 2, u, "t2", "done", None, "x", "x"),
        )
    plan = {
        "ready_recipients": [{"tg_user_id": u, "items": [{"task_uuid": "t1"}, {"task_uuid": "t2"}]}]
    }
    states = p._pair_delivery_states(2, plan)
    assert states[(u, "t1")] == "delivered"
    assert states[(u, "t2")] == "delivery_unknown"


@pytest.mark.asyncio
async def test_024_review5_comment_after_403_proves_ui_delivery(tmp_path):
    p, repo, api, *_ = make_pilot(tmp_path)
    u = 5103
    item1 = {"task_uuid": "t1", "public_id": "T-1", "title": "T1"}
    item2 = {"task_uuid": "t2", "public_id": "T-2", "title": "T2"}
    with repo.tx() as c:
        for version, items in ((1, [item1]), (2, [item1, item2])):
            c.execute(
                "INSERT INTO yougile_polls(cycle_date,tg_user_id,version,items_json,state,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (p.cycle_date_str(), u, version, json.dumps(items), "delivered", "x", "x"),
            )
        c.execute(
            "INSERT INTO yougile_delivery(action_key,cycle_date,kind,tg_user_id,state,created_at,updated_at)"
            " VALUES(?,?, 'survey',?,'delivered','x','x')",
            (f"yougile:{p.cycle_date_str()}:survey:{u}", p.cycle_date_str(), u),
        )
        c.execute(
            "INSERT INTO yougile_delivery(action_key,cycle_date,kind,tg_user_id,state,created_at,updated_at)"
            " VALUES(?,?, 'survey_update',?,'not_delivered','x','x')",
            (f"yougile:{p.cycle_date_str()}:survey_update:{u}:v2", p.cycle_date_str(), u),
        )
        c.execute(
            "INSERT OR REPLACE INTO yougile_task_comments(cycle_date,plan_version,task_uuid,tg_user_id,"
            "comment,updated_at) VALUES(?,?,?,?,?,?)",
            (p.cycle_date_str(), 2, "t2", u, "Только комментарий", "x"),
        )
    plan = {
        "ready_recipients": [{"tg_user_id": u, "items": [{"task_uuid": "t1"}, {"task_uuid": "t2"}]}]
    }
    states = p._pair_delivery_states(2, plan)
    assert states[(u, "t2")] == "delivered"


def test_024_review5_malformed_url_port_no_crash():
    from commune_secretary.meeting.models import (
        MeetingHeader,
        MeetingModel,
        Membership,
        ProtocolDoc,
        Question,
        QuestionOrigin,
        Section,
        TaskCard,
        TimeBoundaries,
    )
    from commune_secretary.meeting.rendering import (
        build_rich_message,
        render_markdown,
        render_strict_text,
    )

    m = MeetingModel(
        page_uuid="p",
        meeting_date="2026-12-22",
        header=MeetingHeader(meeting_date="2026-12-22"),
        duties=[],
        questions=[
            Question(
                card=TaskCard(
                    task_uuid="a",
                    public_id="RNDM-100",
                    title="Карточка",
                    url="https://yougile.com:bad/team/demo/#RNDM-100",
                ),
                section=Section.NEW_QUESTIONS,
                origin=QuestionOrigin.NEW,
                membership=Membership.CONFIRMED,
            )
        ],
        boundaries=TimeBoundaries(meeting_date="2026-12-22"),
    )
    doc = ProtocolDoc(meeting=m, generated_from_version="test")
    assert "Ссылка не подтверждена" in render_strict_text(doc)
    assert "yougile.com:bad" not in render_markdown(doc)
    assert "yougile.com:bad" not in str(build_rich_message(doc).rich_message)


def test_024_review5_telegram_prefix_title_sanitized():
    from types import SimpleNamespace

    from commune_secretary.meeting.rendering import _card_label, _link_or_id
    from commune_secretary.publication_blocks import title_link

    card = SimpleNamespace(
        title="telegram:123456789",
        public_id="RNDM-100",
        url="https://ru.yougile.com/team/demo/#RNDM-100",
    )
    assert _card_label(card) == "RNDM-100"
    assert "telegram:123456789" not in _link_or_id(card)
    assert "telegram:123456789" not in str(title_link(card.title, card.url, card.public_id))
