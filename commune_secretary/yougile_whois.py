"""Компактное коллективное распознавание имён для контура YouGile (0.2.2).

Явный выбор допущенного участника — единственное основание привязки имени.
Никакого LLM, автоматического fuzzy-назначения или записи в YouGile.
"""

from __future__ import annotations

import contextlib
import json
import logging
from datetime import UTC
from typing import Any

from .domain import MembershipState
from .ui.whois_order import (
    Candidate,
    candidate_page,
    normalize_name,
    rank_candidates,
    restore_snapshot,
)
from .ui.whois_ui import render_optional_username, render_whois
from .ui_owner import claim as claim_owner
from .ui_owner import is_current, known_message_ids, retire

log = logging.getLogger(__name__)


def encode_wy(request_id: int, action: str, arg: str | None = None) -> str:
    if not isinstance(request_id, int) or request_id <= 0:
        raise ValueError("bad request")
    value = f"wy:{request_id}:{action}" + (f":{arg}" if arg is not None else "")
    if len(value.encode("utf-8")) > 64:
        raise ValueError("callback too long")
    return value


def parse_wy(data: str) -> tuple[str, int | None, str | None, str | None] | None:
    parts = (data or "").split(":")
    if len(parts) < 2 or parts[0] != "wy":
        return None
    if parts[1] == "open":
        return ("open", None, None, None)
    if len(parts) < 3:
        return None
    try:
        rid = int(parts[1])
    except ValueError:
        return None
    act = parts[2]
    arg = parts[3] if len(parts) > 3 else None
    return (act, rid, arg, None)


def _ui_screen(view: Any) -> Any:
    from .surveys.ui_render import Screen

    rows = [[{"text": b.text, "callback_data": b.data} for b in row] for row in view.rows]
    return Screen(view.text, {"inline_keyboard": rows}, parse_mode=None)


def _member_rows(repo):
    return repo.conn.execute(
        "SELECT * FROM members WHERE tg_user_id > 0 ORDER BY tg_user_id"
    ).fetchall()


def _eligible_member(row) -> bool:
    return (
        row["tg_user_id"] > 0
        and str(row["membership_state"]) == MembershipState.ACTIVE.value
        and row["can_dm"] in (1, True)
    )


def _ranked_for(repo, raw_name: str) -> list[Candidate]:
    from .domain import Member

    members = []
    for row in _member_rows(repo):
        members.append(
            Member(
                tg_user_id=int(row["tg_user_id"]),
                display_name=str(row["display_name"] or ""),
                username=row["username"],
                name_variants=list(json.loads(row["name_variants"] or "[]")),
                is_group_member=True,
                can_dm=bool(row["can_dm"]),
                membership_state=MembershipState(str(row["membership_state"])),
            )
        )
    ranked = list(rank_candidates(raw_name, members))
    # Одинаковые видимые имена различаем известным username, если он уникален.
    labels: dict[str, list[Candidate]] = {}
    for c in ranked:
        labels.setdefault(c.label.strip().lower(), []).append(c)
    usernames = {m.tg_user_id: (m.username or "").strip() for m in members}
    user_counts: dict[str, int] = {}
    for value in usernames.values():
        key = value.lower().lstrip("@")
        if key:
            user_counts[key] = user_counts.get(key, 0) + 1
    adjusted: list[Candidate] = []
    for c in ranked:
        group = labels.get(c.label.strip().lower(), [])
        label = c.label
        if len(group) > 1:
            uname = usernames.get(c.tg_user_id, "").lstrip("@")
            if uname and user_counts.get(uname.lower()) == 1:
                label = f"{c.label} (@{uname})"
            else:
                label = f"{c.label} · {c.tg_user_id}"
        adjusted.append(Candidate(c.tg_user_id, label, c.distance, c.variant_count))
    return adjusted


def _snapshot_records(candidates: list[Candidate]) -> str:
    return json.dumps([c.to_record() for c in candidates], ensure_ascii=False)


def _snapshot(recipient) -> list[Candidate]:
    try:
        rows = json.loads(recipient["snapshot_json"] or "[]")
        return list(restore_snapshot(rows))
    except Exception:
        return []


def _open_requests(repo, cycle_date: str):
    return repo.conn.execute(
        "SELECT * FROM yougile_whois_requests WHERE cycle_date=? ORDER BY id",
        (cycle_date,),
    ).fetchall()


def sync_requests(pilot, now) -> None:
    """Создать по одному запросу на уникальное неразрешённое имя ответственного."""
    cycle = pilot._cycle_row()
    if cycle is None:
        return
    plan, err = pilot._read_frozen_plan(cycle)
    if plan is None:
        return
    version = int(cycle["plan_version"] or plan.get("plan_version") or 0)
    created = 0
    for item in plan.get("items") or []:
        for ref in item.get("assignees") or []:
            raw = str(ref.get("raw_name") or "").strip()
            if not raw or str(ref.get("status") or "").lower() == "resolved":
                continue
            if raw.lower().startswith("yougile:"):
                continue
            norm = normalize_name(raw)
            if not norm:
                continue
            # Имя уже однозначно подтверждено в реестре — не спрашиваем снова.
            if _name_known(pilot.repo, raw):
                continue
            with pilot.repo.tx() as c:
                cur = c.execute(
                    "INSERT OR IGNORE INTO yougile_whois_requests"
                    "(cycle_date, norm_name, raw_name, state, source_version,"
                    " reconcile_state, created_at) VALUES(?,?,?,?,?,?,?)",
                    (
                        pilot.cycle_date_str(),
                        norm,
                        raw,
                        "open",
                        version,
                        "",
                        now.isoformat(),
                    ),
                )
                if cur.rowcount == 1:
                    created += 1
    if created:
        pilot.repo.log(
            "yougile_whois_created",
            f"cycle={pilot.cycle_date_str()} created={created}",
        )


def _name_known(repo, raw: str) -> bool:
    norm = normalize_name(raw)
    if not norm:
        return False
    for row in _member_rows(repo):
        if not _eligible_member(row):
            continue
        names = [row["display_name"] or ""]
        with contextlib.suppress(Exception):
            names.extend(json.loads(row["name_variants"] or "[]"))
        if any(normalize_name(str(n)) == norm for n in names if n):
            return True
    return False


def _whois_queue_for(repo, cycle_date: str, user_id: int):
    return repo.conn.execute(
        "SELECT p.*, r.raw_name, r.norm_name, r.state AS request_state"
        " FROM yougile_whois_recipients p"
        " JOIN yougile_whois_requests r ON r.id=p.request_id"
        " WHERE r.cycle_date=? AND p.user_id=? AND r.state='open'"
        " AND p.state IN ('queued','invited','opened','waiting')"
        " ORDER BY r.id, p.request_id LIMIT 1",
        (cycle_date, int(user_id)),
    ).fetchone()


def has_open_for(repo, cycle_date: str, user_id: int) -> bool:
    return _whois_queue_for(repo, cycle_date, user_id) is not None


def menu_button(repo, cycle_date: str, user_id: int):
    if not has_open_for(repo, cycle_date, user_id):
        return None
    return {"text": "Помочь с распознаванием", "callback_data": "wy:open"}


def _ensure_recipients(pilot, req, now) -> list[Any]:
    repo = pilot.repo
    existing = repo.conn.execute(
        "SELECT * FROM yougile_whois_recipients WHERE request_id=? ORDER BY user_id",
        (int(req["id"]),),
    ).fetchall()
    asked = {int(r["user_id"]) for r in existing}
    # Продолжаем пул только когда все прежние опрошенные закончили ответ
    # (или ещё не получили приглашение в текущей волне).
    terminal = {"unknown", "suggested", "answered", "closed"}
    active = [r for r in existing if str(r["state"]) not in terminal]
    if existing and active:
        return list(existing)
    eligible = [
        int(r["tg_user_id"])
        for r in _member_rows(repo)
        if _eligible_member(r) and int(r["tg_user_id"]) not in asked
    ]
    chosen = eligible[:3]
    snapshot = _snapshot_records(_ranked_for(repo, str(req["raw_name"])))
    for uid in chosen:
        repo.conn.execute(
            "INSERT OR IGNORE INTO yougile_whois_recipients"
            "(request_id, user_id, state, snapshot_json, page, mode, updated_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (int(req["id"]), uid, "waiting", snapshot, 0, "list", now.isoformat()),
        )
    repo.conn.commit()
    return list(
        repo.conn.execute(
            "SELECT * FROM yougile_whois_recipients WHERE request_id=? ORDER BY user_id",
            (int(req["id"]),),
        ).fetchall()
    )


def _has_pending_tasks(pilot, uid: int, now) -> bool:
    if now >= pilot.bounds["deadline"]:
        return False
    try:
        plan, ver, items, delivery, _err = pilot._ui_plan_for(int(uid))
        if plan is None or not items:
            return False
        answers = pilot._ui_answers(int(uid), int(ver))
        ui = pilot._ui()
        tasks = pilot._ui_tasks(items)
        return any(not answers.get(t.uuid, ui.Answer()).answered for t in tasks)
    except Exception:
        return False


async def _deliver_invitation(pilot, req, recipient, now) -> bool:
    uid = int(recipient["user_id"])
    if not pilot._may_send(uid):
        return False
    # Незавершённый ввод (комментарий, имя, username, админ-форма) не перехватываем.
    legacy_state = pilot.repo.get_ui_state(uid).get("screen") or {}
    if legacy_state.get("s") in ("cm", "cmst", "name", "enme", "add_member", "wusr"):
        return False
    try:
        ver_now = int((pilot._cycle_row() or {})["plan_version"] or 1)
        if pilot._ui_state(uid, ver_now).get("comment_focus") is not None:
            return False
    except Exception:
        pass
    if str(recipient["mode"]) == "username":
        return False
    rstate = str(recipient["state"])
    if rstate in ("waiting", "queued") and _has_pending_tasks(pilot, uid, now):
        if rstate != "queued":
            pilot.repo.conn.execute(
                "UPDATE yougile_whois_recipients SET state='queued', updated_at=?"
                " WHERE request_id=? AND user_id=?",
                (now.isoformat(), int(req["id"]), uid),
            )
            pilot.repo.conn.commit()
        return False
    candidates = _snapshot(recipient)
    view = render_whois(
        int(req["id"]),
        str(req["raw_name"]),
        candidates,
        int(recipient["page"]),
        encode=encode_wy,
    )
    screen = _ui_screen(view)
    cycle_date = pilot.cycle_date_str()
    try:
        rnd = int(req["reopen_round"] or 0)
    except (IndexError, KeyError):
        rnd = 0
    suffix = f":r{rnd}" if rnd else ""
    akey = f"yougile:{cycle_date}:whois:{int(req['id'])}:{uid}{suffix}"
    ts = now.isoformat()
    with pilot.repo.tx() as c:
        c.execute(
            "INSERT OR IGNORE INTO yougile_delivery(action_key, cycle_date, kind,"
            " tg_user_id, state, created_at, updated_at) VALUES(?,?,'whois',?,'prepared',?,?)",
            (akey, cycle_date, uid, ts, ts),
        )
    if not pilot._claim_action(akey, now):
        # Уже отправлено/в процессе/исход неизвестен: повтор приглашения не шлём.
        return False
    previous = None
    own = pilot.repo.get_ui_owner(uid)
    if own:
        previous = own.get("message_id")
    try:
        msg = await pilot.api.send_message(
            uid,
            screen.text,
            screen.reply_markup,
            parse_mode=None,
            disable_web_page_preview=True,
        )
    except Exception as exc:  # noqa: BLE001
        pilot._retry_or_fail(akey, now, exc, pilot.bounds.get("deadline"))
        log.info("whois invitation failed uid=%s: %s", uid, type(exc).__name__)
        return False
    mid = int(msg["message_id"])
    old_ids = known_message_ids(pilot.repo, uid)
    claim_owner(pilot.repo, uid, mid, "yougile:whois")
    pilot.repo.conn.execute(
        "UPDATE yougile_whois_recipients SET state='invited', message_id=?,"
        " snapshot_json=?, page=0, mode='list', updated_at=?"
        " WHERE request_id=? AND user_id=?",
        (
            mid,
            _snapshot_records(candidates)
            if not recipient["snapshot_json"]
            else recipient["snapshot_json"],
            now.isoformat(),
            int(req["id"]),
            uid,
        ),
    )
    pilot.repo.conn.commit()
    pilot._finish_action(akey, now, state="delivered", message_id=mid, kind="whois", tg_user_id=uid)
    others = [m for m in old_ids if m != mid and m != previous]
    if previous and previous != mid and previous not in others:
        others.append(int(previous))
    if others:
        await retire(pilot.api, uid, others, current=mid)
    return True


async def tick(pilot, now) -> None:
    """Синхронизировать запросы, раздать приглашения и пересобрать план."""
    if pilot.mode != "pilot" or not pilot.b_enabled:
        return
    cycle = pilot._cycle_row()
    if cycle is None or not pilot._has_frozen_plan(cycle):
        return
    sync_requests(pilot, now)
    if now < pilot.bounds["deadline"]:
        for req in _open_requests(pilot.repo, pilot.cycle_date_str()):
            recipients = _ensure_recipients(pilot, req, now)
            for recipient in recipients:
                if str(recipient["state"]) in ("waiting", "queued"):
                    await _deliver_invitation(pilot, req, recipient, now)
    await reconcile_pending(pilot, now)


async def reconcile_pending(pilot, now) -> None:
    repo = pilot.repo
    rows = repo.conn.execute(
        "SELECT * FROM yougile_whois_requests WHERE cycle_date=?"
        " AND state IN ('resolved','open') AND reconcile_state='pending'"
        " ORDER BY resolved_at, id",
        (pilot.cycle_date_str(),),
    ).fetchall()
    for req in rows:
        if now >= pilot.bounds["deadline"]:
            # Вне окна привязка сохранена для будущих циклов; замороженную
            # сводку и просроченный опрос не трогаем.
            repo.conn.execute(
                "UPDATE yougile_whois_requests SET reconcile_state='saved_for_future' WHERE id=?",
                (int(req["id"]),),
            )
            repo.conn.commit()
            continue
        try:
            src = pilot._open_source()
            res = src.list_open_tasks()
            live = {t.uuid: t for t in res.items}
            if not res.complete:
                continue
            revoked_norm = str(req["revoked_norm"] or "")
            revoked_uid = req["revoked_uid"]
            prepared = pilot._reconcile_prepare(
                now,
                live_tasks=live,
                reason="0.2.2-whois-resolution",
                revoked_norm=revoked_norm,
                revoked_uid=int(revoked_uid) if revoked_uid is not None else None,
            )
            result = pilot.activate_reconciled_plan(prepared, now)
            new_version = int(
                result.get("new_version") or result.get("version") or prepared["new_version"]
            )
            repo.conn.execute(
                "UPDATE yougile_whois_requests SET reconcile_state='done',"
                " reconcile_version=?, revoked_norm='', revoked_uid=NULL WHERE id=?",
                (new_version, int(req["id"])),
            )
            repo.conn.commit()
        except Exception as exc:  # noqa: BLE001
            log.info("whois reconcile pending: %s", type(exc).__name__)
            repo.log(
                "yougile_whois_reconcile_pending",
                f"cycle={pilot.cycle_date_str()} request={int(req['id'])}"
                f" error={type(exc).__name__}",
            )


async def revoke_and_reconcile(
    pilot,
    request_id: int,
    *,
    expected_chosen_id: int,
    actor_id: int,
    reason: str,
    now,
    reconcile: bool = True,
) -> dict[str, Any]:
    """Адресно отозвать ошибочную привязку и пересобрать активный план версией v+1."""
    result = revoke_resolution(
        pilot,
        int(request_id),
        expected_chosen_id=int(expected_chosen_id),
        actor_id=int(actor_id),
        reason=reason,
        now=now,
    )
    if result.get("status") != "revoked":
        return result
    uid = int(expected_chosen_id)
    own = pilot.repo.get_ui_owner(uid)
    current = own["message_id"] if own is not None and own["message_id"] is not None else None
    known = known_message_ids(pilot.repo, uid)
    stale = [int(m) for m in known if int(m) != int(current or 0)]
    if stale:
        await retire(pilot.api, uid, stale, current=current)
    if not reconcile:
        pilot.repo.conn.execute(
            "UPDATE yougile_whois_requests SET reconcile_state='', revoked_norm='',"
            " revoked_uid=NULL"
            " WHERE id=? AND cycle_date=? AND state='open'"
            " AND reconcile_state='pending'",
            (int(request_id), pilot.cycle_date_str()),
        )
        pilot.repo.conn.commit()
        return result
    try:
        got = pilot._open_source().list_open_tasks()
        if not got.complete:
            result["reconcile"] = "source_incomplete"
            pilot.repo.log(
                "yougile_whois_reconcile_pending",
                f"cycle={pilot.cycle_date_str()} request={int(request_id)}"
                f" reason=source_incomplete",
            )
            return result
        live = {t.uuid: t for t in got.items}
        prepared = pilot._reconcile_prepare(
            now,
            live_tasks=live,
            reason=f"0.2.3-whois-revoke:{int(request_id)}:{str(reason).strip()}",
            revoked_norm=str(result.get("revoked_norm") or ""),
            revoked_uid=int(expected_chosen_id),
        )
        activated = pilot.activate_reconciled_plan(prepared, now)
        version = int(
            activated.get("new_version") or activated.get("version") or prepared["new_version"]
        )
        pilot.repo.conn.execute(
            "UPDATE yougile_whois_requests SET reconcile_state='done',"
            " reconcile_version=?, revoked_norm='', revoked_uid=NULL"
            " WHERE id=? AND cycle_date=?",
            (version, int(request_id), pilot.cycle_date_str()),
        )
        pilot.repo.conn.commit()
        result["reconciled"] = True
        result["plan_version"] = version
    except Exception as exc:  # noqa: BLE001
        log.info("whois revoke reconcile failed: %s", type(exc).__name__)
        pilot.repo.log(
            "yougile_whois_reconcile_pending",
            f"cycle={pilot.cycle_date_str()} request={int(request_id)}"
            f" reason=revoke error={type(exc).__name__}",
        )
        result["reconcile"] = f"error:{type(exc).__name__}"
    return result


def _member_by_id(repo, uid: int):
    return repo.conn.execute("SELECT * FROM members WHERE tg_user_id=?", (int(uid),)).fetchone()


def _name_conflict(repo, norm: str, uid: int) -> bool:
    for row in _member_rows(repo):
        if not _eligible_member(row):
            continue
        other = int(row["tg_user_id"]) != int(uid)
        names = [row["display_name"] or ""]
        with contextlib.suppress(Exception):
            names.extend(json.loads(row["name_variants"] or "[]"))
        if other and any(normalize_name(str(n)) == norm for n in names if n):
            return True
    return False


def _resolve(pilot, req, resolver_id: int, chosen_id: int, now) -> str:
    """Атомарно: alias + решение запроса + очередь reconciliation."""
    repo = pilot.repo
    chosen = _member_by_id(repo, chosen_id)
    if chosen is None or not _eligible_member(chosen):
        return "inactive"
    if not pilot._may_send(resolver_id):
        return "forbidden"
    norm = str(req["norm_name"])
    conflict = _name_conflict(repo, norm, chosen_id)
    raw = str(req["raw_name"]).strip()
    added_alias = ""
    with repo.tx() as c:
        cur = c.execute(
            "UPDATE yougile_whois_requests SET state=?, resolution_user_id=?,"
            " resolved_by=?, resolved_at=?, reconcile_state=?,"
            " resolution_added_alias=?, revoked_norm='', revoked_uid=NULL"
            " WHERE id=? AND cycle_date=? AND state='open'",
            (
                "conflict" if conflict else "resolved",
                int(chosen_id),
                int(resolver_id),
                now.isoformat(),
                "" if conflict else "pending",
                "",
                int(req["id"]),
                pilot.cycle_date_str(),
            ),
        )
        if cur.rowcount != 1:
            return "already"
        if not conflict:
            row = c.execute(
                "SELECT name_variants FROM members WHERE tg_user_id=?",
                (int(chosen_id),),
            ).fetchone()
            variants = []
            try:
                variants = list(json.loads(row["name_variants"] or "[]"))
            except Exception:
                variants = []
            norm_raw = normalize_name(raw) if raw else ""
            equivalent = bool(raw) and any(
                normalize_name(str(v)) == norm_raw for v in variants
            )
            if raw and not equivalent:
                variants.append(raw)
                added_alias = raw
            c.execute(
                "UPDATE members SET name_variants=?, updated_at=? WHERE tg_user_id=?",
                (json.dumps(variants, ensure_ascii=False), now.isoformat(), int(chosen_id)),
            )
            c.execute(
                "UPDATE yougile_whois_requests SET resolution_added_alias=?"
                " WHERE id=? AND cycle_date=?",
                (added_alias, int(req["id"]), pilot.cycle_date_str()),
            )
        c.execute(
            "UPDATE yougile_whois_recipients SET state='answered', updated_at=?"
            " WHERE request_id=? AND user_id=?",
            (now.isoformat(), int(req["id"]), int(resolver_id)),
        )
    pilot.repo.log(
        "yougile_whois_resolved" if not conflict else "yougile_whois_conflict",
        f"cycle={pilot.cycle_date_str()} request={int(req['id'])}"
        f" chosen={int(chosen_id)} resolver={int(resolver_id)}",
    )
    return "conflict" if conflict else "resolved"


def revoke_resolution(
    pilot,
    request_id: int,
    *,
    expected_chosen_id: int,
    actor_id: int,
    reason: str,
    now,
) -> dict[str, Any]:
    """Адресно отозвать ошибочную привязку имени с аудитом и открыть вопрос заново.

    Сохраняет остальные варианты имени, историю версий плана и ответы по
    другим парам (UUID карточки, Telegram ID). Старый экран WhoIs гасится:
    его message_id снимается с получателя, поэтому прежний callback отвергается.
    """
    repo = pilot.repo
    if not str(reason or "").strip():
        raise ValueError("reason required")
    admin = int(getattr(pilot.settings, "admin_user_id", 0) or 0)
    if admin <= 0 or int(actor_id) != admin:
        return {"status": "forbidden"}
    req = repo.conn.execute(
        "SELECT * FROM yougile_whois_requests WHERE id=? AND cycle_date=?",
        (int(request_id), pilot.cycle_date_str()),
    ).fetchone()
    if req is None:
        return {"status": "not_found"}
    if str(req["state"]) != "resolved":
        return {"status": "not_resolved"}
    if int(req["resolution_user_id"] or 0) != int(expected_chosen_id):
        return {"status": "mapping_mismatch"}
    cycle = pilot._cycle_row()
    if cycle is not None and cycle["summary_frozen_at"]:
        return {"status": "summary_frozen"}
    norm = str(req["norm_name"])
    chosen = _member_by_id(repo, int(expected_chosen_id))
    if chosen is None:
        return {"status": "member_missing"}
    try:
        variants = list(json.loads(chosen["name_variants"] or "[]"))
    except Exception:
        variants = []
    raw_name = str(req["raw_name"]).strip()
    added_alias = req["resolution_added_alias"]
    if added_alias is None:
        # Записи 0.2.2 не хранили provenance: удаляем только точное значение
        # raw_name, не затрагивая ранее существовавшие варианты с той же
        # нормализацией.
        kept = [v for v in variants if str(v).strip() != raw_name]
    elif str(added_alias) == "":
        kept = list(variants)
    else:
        kept = [v for v in variants if str(v).strip() != str(added_alias).strip()]
    removed = len(kept) != len(variants)
    resolver = int(req["resolved_by"] or req["resolution_user_id"] or 0)
    detail = (
        f"cycle={pilot.cycle_date_str()} request={int(request_id)}"
        f" chosen={int(expected_chosen_id)} resolver={resolver}"
        f" actor={int(actor_id)} removed_alias={'yes' if removed else 'no'}"
        f" reason={str(reason).strip()}"
    )
    with repo.tx() as c:
        c.execute(
            "UPDATE members SET name_variants=?, updated_at=? WHERE tg_user_id=?",
            (json.dumps(kept, ensure_ascii=False), now.isoformat(), int(expected_chosen_id)),
        )
        c.execute(
            "UPDATE yougile_whois_requests SET state='open', resolution_user_id=NULL,"
            " resolved_by=NULL, resolved_at=NULL, reconcile_state='pending',"
            " reconcile_version=NULL, resolution_added_alias=NULL,"
            " reopen_round=COALESCE(reopen_round,0)+1,"
            " revoked_norm=?, revoked_uid=?"
            " WHERE id=? AND cycle_date=?",
            (norm, int(expected_chosen_id), int(request_id), pilot.cycle_date_str()),
        )
        c.execute(
            "UPDATE yougile_whois_recipients SET state='closed', mode='done',"
            " message_id=NULL, updated_at=? WHERE request_id=? AND user_id=?",
            (now.isoformat(), int(request_id), resolver),
        )
        c.execute(
            "UPDATE yougile_whois_recipients SET state='queued', mode='list', page=0,"
            " message_id=NULL, updated_at=? WHERE request_id=? AND user_id<>?"
            " AND state IN ('queued','invited','opened','waiting')",
            (now.isoformat(), int(request_id), resolver),
        )
        c.execute(
            "INSERT INTO event_log(at, kind, detail) VALUES(?,?,?)",
            (now.astimezone(UTC).isoformat(), "yougile_whois_revoked", detail),
        )
    return {
        "status": "revoked",
        "removed_alias": removed,
        "kept_variants": len(kept),
        "revoked_norm": norm,
    }


def _active_recipient(repo, cycle_date: str, user_id: int, request_id: int):
    return repo.conn.execute(
        "SELECT p.*, r.raw_name, r.norm_name, r.state AS request_state"
        " FROM yougile_whois_recipients p"
        " JOIN yougile_whois_requests r ON r.id=p.request_id"
        " WHERE r.cycle_date=? AND p.request_id=? AND p.user_id=?",
        (cycle_date, int(request_id), int(user_id)),
    ).fetchone()


def _has_active_whois(repo, cycle_date: str, user_id: int, message_id: int | None) -> bool:
    if message_id is None:
        return False
    row = repo.conn.execute(
        "SELECT 1 FROM yougile_whois_recipients p"
        " JOIN yougile_whois_requests r ON r.id=p.request_id"
        " WHERE r.cycle_date=? AND p.user_id=? AND p.message_id=?"
        " AND p.mode IN ('list','username') AND r.state='open'",
        (cycle_date, int(user_id), int(message_id)),
    ).fetchone()
    return row is not None


async def _restore_screen(pilot, uid: int, ver: int, mid: int, now) -> None:
    try:
        # Возврат к актуальному экрану нового контура тем же сообщением:
        # show_start обновит состояние меню и отредактирует канонический экран.
        await pilot.show_start(uid, now, message_id=int(mid))
    except Exception as exc:  # noqa: BLE001
        log.info("whois restore failed: %s", type(exc).__name__)


async def _edit_recipient(pilot, uid: int, mid: int, screen, now) -> bool:
    try:
        await pilot.api.edit_message_text(
            uid,
            int(mid),
            screen.text,
            screen.reply_markup,
            parse_mode=screen.parse_mode,
            disable_web_page_preview=True,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        if "not modified" in str(exc).lower():
            return True
        log.info("whois edit failed: %s", type(exc).__name__)
        return False


async def _answer(pilot, cq_id, text):
    with contextlib.suppress(Exception):
        await pilot._answer(cq_id, text)


async def handle_callback(
    pilot,
    cq_id: str | None,
    user_id: int | None,
    chat_id: int | None,
    message_id: int | None,
    data: str,
    now,
) -> None:
    parsed = parse_wy(data)
    if parsed is None:
        return
    act, rid, arg, _ = parsed
    if user_id is None or chat_id != user_id:
        await _answer(pilot, cq_id, "Нет доступа")
        return
    if not pilot._may_send(int(user_id)):
        await _answer(pilot, cq_id, "Нет доступа")
        return
    if message_id is None or not is_current(pilot.repo, int(user_id), int(message_id)):
        await _answer(pilot, cq_id, "Кнопки устарели")
        if message_id:
            await retire(pilot.api, int(user_id), [int(message_id)])
        return
    cycle = pilot._cycle_row()
    if cycle is None:
        await _answer(pilot, cq_id, "Кнопки устарели")
        return
    ver = int(cycle["plan_version"] or 1)
    if act == "open":
        recipient = _whois_queue_for(pilot.repo, pilot.cycle_date_str(), int(user_id))
        if recipient is None:
            await _answer(pilot, cq_id, "Кнопки устарели")
            return
        req = pilot.repo.conn.execute(
            "SELECT * FROM yougile_whois_requests WHERE id=?",
            (int(recipient["request_id"]),),
        ).fetchone()
        if req is None or req["state"] != "open":
            await _answer(pilot, cq_id, "Кнопки устарели")
            return
        if recipient["state"] == "waiting":
            pilot.repo.conn.execute(
                "UPDATE yougile_whois_recipients SET state='queued', updated_at=?"
                " WHERE request_id=? AND user_id=?",
                (now.isoformat(), int(req["id"]), int(user_id)),
            )
        candidates = _snapshot(recipient)
        screen = _ui_screen(
            render_whois(int(req["id"]), str(req["raw_name"]), candidates, 0, encode=encode_wy)
        )
        edited = await _edit_recipient(pilot, int(user_id), int(message_id), screen, now)
        if edited:
            pilot.repo.conn.execute(
                "UPDATE yougile_whois_recipients SET state='opened', message_id=?,"
                " mode='list', page=0, updated_at=? WHERE request_id=? AND user_id=?",
                (int(message_id), now.isoformat(), int(req["id"]), int(user_id)),
            )
            pilot.repo.conn.commit()
            claim_owner(pilot.repo, int(user_id), int(message_id), "yougile:whois")
            await _answer(pilot, cq_id, None)
            return
        # Правка не удалась: не оставляем мёртвую клавиатуру — шлём новый экран.
        fresh = dict(recipient)
        fresh["state"] = "queued"
        if not await _deliver_invitation(pilot, req, fresh, now):
            pilot.repo.conn.execute(
                "UPDATE yougile_whois_recipients SET state='waiting', updated_at=?"
                " WHERE request_id=? AND user_id=?",
                (now.isoformat(), int(req["id"]), int(user_id)),
            )
            pilot.repo.conn.commit()
            await _answer(pilot, cq_id, "Не удалось открыть, попробуй ещё раз")
        else:
            await _answer(pilot, cq_id, None)
        return
    if rid is None:
        await _answer(pilot, cq_id, "Кнопки устарели")
        return
    recipient = _active_recipient(pilot.repo, pilot.cycle_date_str(), int(user_id), rid)
    if recipient is None or recipient["message_id"] != int(message_id):
        await _answer(pilot, cq_id, "Кнопки устарели")
        return
    req = pilot.repo.conn.execute(
        "SELECT * FROM yougile_whois_requests WHERE id=? AND cycle_date=?",
        (int(rid), pilot.cycle_date_str()),
    ).fetchone()
    if req is None:
        await _answer(pilot, cq_id, "Кнопки устарели")
        return
    if req["state"] != "open":
        await _answer(pilot, cq_id, "Кнопки устарели")
        await _restore_screen(pilot, int(user_id), ver, int(message_id), now)
        return
    candidates = _snapshot(recipient)
    page_idx = int(recipient["page"] or 0)
    mode = str(recipient["mode"] or "list")
    if act == "pg":
        if mode != "list" or arg is None or not str(arg).isdigit():
            await _answer(pilot, cq_id, "Кнопки устарели")
            return
        if int(arg) != page_idx + 1:
            await _answer(pilot, cq_id, "Кнопки устарели")
            return
        new_page = candidate_page(candidates, int(arg))
        if new_page.index != int(arg):
            await _answer(pilot, cq_id, "Кнопки устарели")
            return
        pilot.repo.conn.execute(
            "UPDATE yougile_whois_recipients SET page=?, mode='list', updated_at=?"
            " WHERE request_id=? AND user_id=?",
            (int(arg), now.isoformat(), int(rid), int(user_id)),
        )
        pilot.repo.conn.commit()
        screen = _ui_screen(
            render_whois(int(rid), str(req["raw_name"]), candidates, int(arg), encode=encode_wy)
        )
        await _answer(pilot, cq_id, None)
        await _edit_recipient(pilot, int(user_id), int(message_id), screen, now)
        return
    if act == "pk":
        if mode != "list" or arg is None or not str(arg).lstrip("-").isdigit():
            await _answer(pilot, cq_id, "Кнопки устарели")
            return
        visible = candidate_page(candidates, page_idx)
        chosen_ids = {c.tg_user_id for c in visible.candidates}
        chosen_id = int(arg)
        if chosen_id not in chosen_ids:
            await _answer(pilot, cq_id, "Кнопки устарели")
            return
        result = _resolve(pilot, req, int(user_id), chosen_id, now)
        if result == "inactive":
            await _answer(pilot, cq_id, "Кнопки устарели")
            return
        if result == "already":
            await _answer(pilot, cq_id, "Кнопки устарели")
            await _restore_screen(pilot, int(user_id), ver, int(message_id), now)
            return
        if result == "conflict":
            await _answer(pilot, cq_id, "Имя уже связано с другим человеком")
        else:
            await _answer(pilot, cq_id, "Спасибо, записал")
        await _restore_screen(pilot, int(user_id), ver, int(message_id), now)
        return
    if act == "na":
        if mode != "list":
            await _answer(pilot, cq_id, "Кнопки устарели")
            return
        visible = candidate_page(candidates, page_idx)
        if visible.has_other:
            await _answer(pilot, cq_id, "Кнопки устарели")
            return
        pilot.repo.conn.execute(
            "UPDATE yougile_whois_recipients SET mode='username', updated_at=?"
            " WHERE request_id=? AND user_id=?",
            (now.isoformat(), int(rid), int(user_id)),
        )
        pilot.repo.conn.commit()
        screen = _ui_screen(render_optional_username(int(rid), encode=encode_wy))
        await _answer(pilot, cq_id, None)
        await _edit_recipient(pilot, int(user_id), int(message_id), screen, now)
        return
    if act == "nk":
        if mode != "username":
            await _answer(pilot, cq_id, "Кнопки устарели")
            return
        pilot.repo.conn.execute(
            "UPDATE yougile_whois_recipients SET state='unknown', mode='done',"
            " updated_at=? WHERE request_id=? AND user_id=?",
            (now.isoformat(), int(rid), int(user_id)),
        )
        pilot.repo.conn.commit()
        await _answer(pilot, cq_id, "Хорошо")
        await _restore_screen(pilot, int(user_id), ver, int(message_id), now)
        return
    await _answer(pilot, cq_id, "Кнопки устарели")


async def handle_text_input(pilot, user_id: int, text: str, now) -> bool:
    """Необязательный username после конечной кнопки; не глобальная блокировка."""
    repo = pilot.repo
    cycle_date = pilot.cycle_date_str()
    row = repo.conn.execute(
        "SELECT p.*, r.state AS request_state FROM yougile_whois_recipients p"
        " JOIN yougile_whois_requests r ON r.id=p.request_id"
        " WHERE r.cycle_date=? AND p.user_id=? AND p.mode='username'"
        " ORDER BY p.updated_at DESC LIMIT 1",
        (cycle_date, int(user_id)),
    ).fetchone()
    if row is None:
        return False
    own = repo.get_ui_owner(int(user_id))
    mid = own.get("message_id") if own else None
    if row["request_state"] == "open":
        if row["state"] != "opened":
            return False
        value = text.strip()
        if not value or value.startswith("/") or len(value) > 100:
            return True
        repo.conn.execute(
            "UPDATE yougile_whois_recipients SET state='suggested', mode='done',"
            " suggested_username=?, updated_at=? WHERE request_id=? AND user_id=?",
            (value, now.isoformat(), int(row["request_id"]), int(user_id)),
        )
        repo.conn.commit()
        repo.log(
            "yougile_whois_username_suggested",
            f"cycle={cycle_date} request={int(row['request_id'])}",
        )
    else:
        # Запрос уже закрыт другим ответом/конфликтом: не блокируем ввод,
        # закрываем локальный username-режим и возвращаем актуальный экран.
        repo.conn.execute(
            "UPDATE yougile_whois_recipients SET state='closed', mode='done',"
            " updated_at=? WHERE request_id=? AND user_id=?",
            (now.isoformat(), int(row["request_id"]), int(user_id)),
        )
        repo.conn.commit()
    cycle = pilot._cycle_row()
    ver = int(cycle["plan_version"] or 1) if cycle else 1
    if mid:
        await _restore_screen(pilot, int(user_id), ver, int(mid), now)
    return True


def active_for_message(repo, cycle_date: str, user_id: int, message_id: int | None) -> bool:
    return _has_active_whois(repo, cycle_date, user_id, message_id)
