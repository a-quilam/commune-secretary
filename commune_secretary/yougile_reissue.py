"""Однократная повторная рассылка текущего цикла (0.2.2, санкционирована).

Новое сообщение внизу лички, отдельный ledger kind='reissue' уникальный по
(цикл, событие, получатель). Прежние survey-записи и их message_id не
переписываются; прогресс ответов сохраняется.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re

from .ui_owner import claim as claim_owner
from .ui_owner import known_message_ids, retire

log = logging.getLogger(__name__)


def _event_slug(event: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9._-]+", "-", event).strip("-")
    digest = hashlib.sha1(str(event).encode("utf-8")).hexdigest()[:12]
    if not value:
        return f"reissue-{digest}"
    return f"{value[:32]}-{digest}"


def reissue_key(pilot, version: int, tg_id: int, event: str) -> str:
    return (
        f"yougile:{pilot.pilot_date.isoformat()}:reissue:"
        f"{_event_slug(event)}:{int(tg_id)}:v{int(version)}"
    )


def _screen_for(pilot, tid: int, version: int, items: list[dict], now):
    ui = pilot._ui()
    tasks = pilot._ui_tasks(items)
    answers = pilot._ui_answers(tid, version)
    view = ui.initial_view(tasks, answers)
    if view.kind == "menu":
        screen = ui.render_menu(
            tasks,
            answers,
            tag=pilot._ui_tag(),
            version=version,
            editable=now < pilot.bounds["deadline"],
            note="Опрос обновлён, твой прогресс сохранён.",
        )
        return screen, view
    screen = pilot._ui_screen_for_state(
        tid,
        version,
        {
            "kind": view.kind,
            "index": int(view.index or 0),
            "revision": bool(view.revision),
            "comment_focus": None,
        },
        tasks,
        answers,
        now=now,
        plan_present=True,
        delivery_state="delivered",
    )
    return screen, view


async def _send_one(
    pilot,
    akey: str,
    cycle_date: str,
    tid: int,
    version: int,
    items_json: str,
    now,
    *,
    kind: str,
):
    from . import yougile_reissue as _self  # noqa: F401

    repo = pilot.repo
    screen, view = _screen_for(pilot, tid, version, json.loads(items_json), now)
    if not pilot._claim_action(akey, now):
        return ("skipped", None, "already_claimed")
    now = pilot._fresh_now(now)
    if now >= pilot.bounds["deadline"]:
        pilot._finish_action(akey, now, state="not_delivered", error="deadline_after_claim")
        return ("not_delivered", None, "deadline")
    if not pilot._may_send(tid):
        pilot._finish_action(akey, now, state="not_delivered", error="not_admitted_or_no_dm")
        return ("not_delivered", None, "not_admitted_or_no_dm")
    try:
        msg = await pilot.api.send_message(
            tid,
            screen.text,
            screen.reply_markup,
            parse_mode=screen.parse_mode,
            disable_web_page_preview=True,
        )
    except asyncio.CancelledError:
        pilot._finish_action(
            akey, pilot._fresh_now(now), state="delivery_unknown", error="cancelled_in_send"
        )
        raise
    except Exception as exc:  # noqa: BLE001
        outcome = pilot._retry_or_fail(
            akey, pilot._fresh_now(now), exc, pilot.bounds["deadline"]
        )
        return (outcome, None, str(getattr(exc, "description", "") or type(exc).__name__))
    new_mid = int(msg["message_id"])
    old_ids = [
        m for m in known_message_ids(repo, tid, exclude=new_mid) if m != new_mid
    ]
    claim_owner(repo, tid, new_mid, "yougile:screen")
    repo.conn.execute(
        "UPDATE yougile_polls SET view_kind=?, focus_idx=?, edit_revision=0,"
        " comment_focus=NULL, active_message_id=?, updated_at=?"
        " WHERE cycle_date=? AND tg_user_id=? AND version=?",
        (
            view.kind,
            int(view.index or 0),
            new_mid,
            now.isoformat() if hasattr(now, "isoformat") else str(now),
            cycle_date,
            tid,
            version,
        ),
    )
    repo.conn.commit()
    pilot._finish_action(
        akey,
        pilot._fresh_now(now),
        state="delivered",
        message_id=new_mid,
        kind="reissue",
        tg_user_id=tid,
    )
    if old_ids:
        await retire(pilot.api, tid, old_ids, current=new_mid)
    repo.log(
        "yougile_reissue_delivered",
        f"cycle={cycle_date} user={tid} version={version} msg={new_mid}",
    )
    return ("delivered", new_mid, None)


async def reissue_current_cycle(pilot, now, event: str) -> list[tuple[int, str, int | None, str | None]]:
    """Повторно уведомить всех доставленных доступных ответственных цикла."""
    if pilot.mode != "pilot" or not pilot.b_enabled:
        return []
    pilot.sync_cycle(pilot._fresh_now(now))
    cycle = pilot._cycle_row()
    if cycle is None:
        return []
    plan, _err = pilot._read_frozen_plan(cycle)
    if plan is None:
        return []
    version = int(cycle["plan_version"] or plan.get("plan_version") or 1)
    if pilot._fresh_now(now) >= pilot.bounds["deadline"]:
        return []
    results: list[tuple[int, str, int | None, str | None]] = []
    recipients = {
        int(r["tg_user_id"]): r.get("items") or []
        for r in plan.get("ready_recipients") or []
    }
    for tid in sorted(recipients):
        poll = pilot._ui_poll_row(tid, version)
        if poll is None or poll["state"] != "delivered":
            continue
        if not pilot._may_send(tid):
            continue
        akey = reissue_key(pilot, version, tid, event)
        payload_hash = hashlib.sha256(
            json.dumps(
                {"event": _event_slug(event), "items": recipients[tid]},
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        with pilot.repo.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO yougile_delivery"
                "(action_key, cycle_date, kind, tg_user_id, state, payload_hash,"
                " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    akey,
                    pilot.cycle_date_str(),
                    "reissue",
                    tid,
                    "prepared",
                    payload_hash,
                    now.isoformat(),
                    now.isoformat(),
                ),
            )
        status, mid, err = await _send_one(
            pilot,
            akey,
            pilot.cycle_date_str(),
            tid,
            version,
            str(poll["items_json"]),
            now,
            kind="reissue",
        )
        results.append((tid, status, mid, err))
    return results


async def resume_pending(pilot, now) -> None:
    """Довести prepared-попытки reissue после рестарта/лимита (без unknown)."""
    if pilot.mode != "pilot" or not pilot.b_enabled:
        return
    if now >= pilot.bounds["deadline"]:
        return
    rows = pilot.repo.conn.execute(
        "SELECT * FROM yougile_delivery WHERE cycle_date=? AND kind='reissue'"
        " AND state='prepared' ORDER BY updated_at",
        (pilot.cycle_date_str(),),
    ).fetchall()
    for row in rows:
        akey = str(row["action_key"])
        tid = int(row["tg_user_id"])
        keys = row.keys() if hasattr(row, "keys") else ()
        version = int(row["version"]) if "version" in keys else 0
        version = version or _version_from_key(akey)
        cycle = pilot._cycle_row()
        current = int(cycle["plan_version"] or 1) if cycle else 1
        if not version:
            version = current
        if version != current:
            pilot._finish_action(
                akey, now, state="not_delivered", error="plan_version_changed",
                from_states=("prepared",),
            )
            continue
        poll = pilot._ui_poll_row(tid, version)
        if poll is None:
            pilot._finish_action(
                akey, now, state="not_delivered", error="poll_missing",
                from_states=("prepared",),
            )
            continue
        if (
            row["not_before"]
            and pilot.clock.now().isoformat() < row["not_before"]
        ):
            continue
        await _send_one(
            pilot,
            akey,
            pilot.cycle_date_str(),
            tid,
            version,
            str(poll["items_json"]),
            now,
            kind="reissue",
        )


def _version_from_key(akey: str) -> int:
    pos = akey.rfind(":v")
    if pos == -1:
        return 0
    tail = akey[pos + 2 :]
    return int(tail) if tail.isdigit() else 0
