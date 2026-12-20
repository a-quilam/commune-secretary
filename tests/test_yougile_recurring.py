"""Постоянный еженедельный цикл и независимое включение контуров A/B."""

from __future__ import annotations

import pytest

from tests.test_yougile_pilot import U1, make_pilot, msk


@pytest.mark.asyncio
async def test_recurring_selects_tuesday_and_keeps_cycles_separate(tmp_path):
    p, _repo, api, *_ = make_pilot(tmp_path, extra_settings={"yougile_recurring": True})
    await p.tick(msk(2026, 12, 22, 12, 0))
    assert p.cycle_date_str() == "2026-12-22"
    # Воскресенье и понедельник относятся к прошедшему вторнику 22.12.
    await p.tick(msk(2026, 12, 27, 12, 0))
    assert p.cycle_date_str() == "2026-12-22"
    await p.tick(msk(2026, 12, 28, 23, 59))
    assert p.cycle_date_str() == "2026-12-22"
    # Вторник 00:00 МСК — уже новый цикл; в 12:00 он получает свой план.
    await p.tick(msk(2026, 12, 29, 0, 0))
    assert p.cycle_date_str() == "2026-12-29"
    await p.tick(msk(2026, 12, 29, 12, 1))
    rows = p.repo.conn.execute(
        "SELECT cycle_date, plan_json FROM yougile_cycles ORDER BY cycle_date"
    ).fetchall()
    assert {r["cycle_date"] for r in rows} == {"2026-12-22", "2026-12-29"}
    assert all(r["plan_json"] for r in rows)
    assert p._cycle_row()["plan_json"]
    assert len(api.messages(U1, "sendMessage")) == 2  # по одному опросу в каждом цикле


@pytest.mark.asyncio
async def test_a_only_does_not_freeze_or_send_b(tmp_path):
    p, _repo, api, *_ = make_pilot(
        tmp_path,
        extra_settings={
            "yougile_recurring": True,
            "yougile_a_enabled": True,
            "yougile_b_enabled": False,
        },
    )
    await p.tick(msk(2026, 12, 22, 12, 0))
    assert p._cycle_row() is None or not p._cycle_row()["plan_json"]
    assert not api.messages(U1)
    assert not p.is_poll_participant(U1)
    await p.tick(msk(2026, 12, 23, 6, 0))
    rich = [c for c in api.calls if c.method == "sendRichMessage"]
    assert len(rich) == 1
    assert p._cycle_row()["protocol_state"] == "delivered"
    # Повторный тик и следующий вторник не создают второго протокола за 23.12.
    await p.tick(msk(2026, 12, 23, 6, 1))
    await p.tick(msk(2026, 12, 29, 12, 0))
    assert len([c for c in api.calls if c.method == "sendRichMessage"]) == 1
    assert p._cycle_row()["plan_json"] is None


@pytest.mark.asyncio
async def test_b_only_sends_polls_and_never_protocol(tmp_path):
    p, _repo, api, *_ = make_pilot(
        tmp_path,
        extra_settings={
            "yougile_recurring": True,
            "yougile_a_enabled": False,
            "yougile_b_enabled": True,
        },
    )
    await p.tick(msk(2026, 12, 22, 12, 0))
    assert p._cycle_row()["plan_json"]
    assert len(api.messages(U1, "sendMessage")) == 1
    await p.tick(msk(2026, 12, 23, 6, 0))
    assert not [c for c in api.calls if c.method == "sendRichMessage"]
