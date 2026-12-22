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
    assert blob.count("длинная строка") == 5000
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
