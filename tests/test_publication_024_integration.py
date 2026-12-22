"""Run in the actual 0.2.x checkout, not in the standalone overlay environment."""

import json

import pytest

from commune_secretary.publication_blocks import visible_text
from commune_secretary.yougile.models import MeetingPage
from tests.test_yougile_pilot import CHAT, THREAD, U1, FakeSource, make_pilot, msk, task


def _rich_calls(api):
    return [
        c for c in api.calls if c.method == "sendRichMessage" and c.payload.get("chat_id") == CHAT
    ]


@pytest.mark.asyncio
async def test_024_summary_real_dispatch_and_idempotence(tmp_path):
    p, repo, api, *_ = make_pilot(
        tmp_path,
        source=FakeSource(
            tasks=[
                task("t1", "T-1", "Аня + Боря"),
                task("t2", "T-2", "Неизвестный"),
                task("t3", "T-3", None),
            ]
        ),
    )
    await p.tick(msk(2026, 12, 22, 12, 0))
    poll = repo.conn.execute(
        "SELECT message_id FROM yougile_polls WHERE tg_user_id=?", (U1,)
    ).fetchone()
    await p.handle_callback(
        "c024", U1, U1, poll["message_id"], f"yg:s:{p._cycle_tag()}:0:1:b", msk(2026, 12, 22, 13, 0)
    )
    await p.tick(msk(2026, 12, 22, 21, 30))
    snap = json.loads(p._cycle_row()["summary_snapshot"])
    assert snap["counters"]["answered_assignments"] == 1
    assert snap["counters"]["delivered_assignments"] == 2
    assert snap["counters"]["recipients_by_status"]["answered"] == 1
    assert snap["counters"]["recipients_by_status"]["no_response"] == 1
    sends = _rich_calls(api)
    assert len(sends) == 1 and sends[0].payload["message_thread_id"] == THREAD
    message = sends[0].payload["rich_message"]
    assert message == snap["rich_message"]
    text = visible_text(message)
    assert text.count("Задача T-1") == 1
    assert "Есть препятствие" in text and "Боря" in text and "Неизвестный" in text
    assert "Без ответственного" in text
    await p.tick(msk(2026, 12, 22, 21, 31))
    assert len(_rich_calls(api)) == 1
    assert not [
        c for c in api.calls if c.method == "sendMessage" and c.payload.get("chat_id") == CHAT
    ]


@pytest.mark.asyncio
async def test_024_compact_protocol_dispatch_and_details(tmp_path):
    src = FakeSource(
        pages=[
            MeetingPage(
                page_uuid="p-024",
                title="Собрание 22.12.2026",
                content_markdown=(
                    "Ведущий собрания: Вед\nПрисутствуют: Участ\nНачало собрания: 21:52\nКонец собрания: 00:30\n\n---\n\n"
                    "- [x] Проверка дежурства:\n\nРекомендация\nЗона — Участ\n\n- [ ] Пункт\n\n"
                    "**Теремок:**\n\n| | |\n| --- | --- |\n| Комната | Участ |\n"
                ),
            )
        ]
    )
    p, repo, api, *_ = make_pilot(tmp_path, source=src)
    await p.tick(msk(2026, 12, 23, 5, 59))
    assert not _rich_calls(api)
    await p.tick(msk(2026, 12, 23, 6, 0))
    sends = _rich_calls(api)
    assert len(sends) == 1
    assert sends[0].payload["message_thread_id"] == THREAD
    message = sends[0].payload["rich_message"]
    d = [b for b in message["blocks"] if b["type"] == "details"]
    assert len(d) >= 3
    assert all(not b.get("is_open") for b in d)
    assert any("Теремок" in str(b["summary"]) for b in d)
    text = visible_text(message)
    for value in (
        "Собрание коммуны",
        "21:52",
        "00:30",
        "Рекомендация",
        "Комната",
        "II. Старые вопросы",
        "III. Перенесённые вопросы",
        "IV. Новые вопросы",
    ):
        assert value in text
    assert p._cycle_row()["protocol_state"] == "delivered"
    await p.tick(msk(2026, 12, 23, 6, 1))
    assert len(_rich_calls(api)) == 1
