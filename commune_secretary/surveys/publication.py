"""0.2.4 summary: frozen-plan facts, one card, independent answer/delivery axes."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, OrderedDict
from datetime import date

from ..publication_blocks import bold, divider, heading, para, quote, rich, title_link, visible_text

LABELS = {
    "done": "Готово",
    "in_progress": "В работе",
    "postponed": "Отложено",
    "blocked": "Есть препятствие",
}
MONTHS = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]
REC_STATES = (
    "answered",
    "partially_answered",
    "no_response",
    "not_polled",
    "not_delivered",
    "delivery_unknown",
)


def _uid(v):
    return v if type(v) is int and v > 0 else None


def _norm(s):
    return " ".join(
        unicodedata.normalize("NFKC", str(s or "")).casefold().replace("ё", "е").split()
    )


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _name(value):
    s = str(value or "").strip()
    return s.capitalize() if s.isupper() else s


_TECH_PREFIX_RE = re.compile(r"^(?:tg|telegram|tg_user|user|uid|id)\s*:\s*\d+$", re.I)


def _is_technical(value):
    s = str(value or "").strip()
    return (
        bool(_UUID_RE.fullmatch(s))
        or bool(_TECH_PREFIX_RE.fullmatch(s))
        or bool(re.fullmatch(r"\d{5,}", s))
        or s.startswith(("yougile:", "yougile_user:"))
    )


def _plural(n, one, few, many):
    if 11 <= n % 100 <= 14:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def _day(s):
    try:
        d = date.fromisoformat(s)
        return f"{d.day} {MONTHS[d.month - 1]} {d.year}"
    except (ValueError, TypeError):
        return str(s or "Дата не указана")


def build_snapshot(
    plan,
    deliveries,
    answers,
    comments,
    *,
    pair_deliveries=None,
    cycle_date,
    frozen_at,
    frozen_at_msk,
    team_base=None,
):
    """Pure adapter. answers/comments keyed by (TG ID, task UUID), from active version only.

    No live YouGile lookup, no matching by display name, no write. The existing
    ready_recipients gate remains authoritative; raw names are display evidence.
    """
    from ..yougile.links import PUBLIC_ID_RE, task_url

    allowed = {
        (r["tg_user_id"], str(i["task_uuid"])) for r in plan["ready_recipients"] for i in r["items"]
    }
    grouped = OrderedDict()
    for item in plan["items"]:
        uid = str(item["task_uuid"])
        grouped.setdefault(uid, []).append(item)
    rows = []
    recipients = {}
    no_address = 0
    links_verified = bool(task_url(team_base, "DEMO-1"))
    card_notes: dict[str, list[str]] = {}
    for uuid, copies in grouped.items():
        item = copies[0]
        refs = [p for i in copies for p in (i.get("assignees") or [])]
        assignments = [a for i in copies for a in (i.get("assignments") or [])]
        eligible = {
            a["tg_user_id"]
            for a in assignments
            if a.get("delivery_eligible") is True
            and _uid(a.get("tg_user_id"))
            and (a["tg_user_id"], uuid) in allowed
        }
        known = OrderedDict()
        uncertainty_by_key: dict[str, str] = {}
        unmapped_native = False
        for p in refs:
            tid = _uid(p.get("member_tg_id"))
            name = _name(p.get("raw_name") or p.get("member_display_name"))
            # Never render technical IDs as people. Unknown native refs without
            # a name are evidence, not automatically a separate human.
            if _is_technical(name):
                name = ""
            if not tid and not name:
                unmapped_native = True
                continue
            key = f"tg:{tid}" if tid else "name:" + _norm(name)
            known.setdefault(key, (tid, name or "Имя не установлено"))
            ref_status = str(p.get("status") or "")
            if ref_status in ("conflicting_assignment", "ambiguous_person"):
                uncertainty_by_key.setdefault(
                    key,
                    "conflicting_assignment"
                    if ref_status == "conflicting_assignment"
                    else "ambiguous_assignment",
                )
            elif ref_status == "unknown_person":
                uncertainty_by_key.setdefault(key, "unconfirmed_identity")
        for a in assignments:
            tid = _uid(a.get("tg_user_id"))
            if tid:
                known.setdefault(f"tg:{tid}", (tid, "Имя не установлено"))
        conflict = any(i.get("merge_code") == "CONFLICTING_ASSIGNMENT" for i in copies) or any(
            str(p.get("status") or "") == "conflicting_assignment" for p in refs
        )
        ambiguous = any(str(p.get("status") or "") == "ambiguous_person" for p in refs)
        notes: list[str] = []
        if conflict:
            notes.append("conflicting_assignment")
        if ambiguous:
            notes.append("ambiguous_assignment")
        if unmapped_native:
            notes.append("unresolved_native")
        if notes:
            card_notes[uuid] = notes
        # Links and labels are generated only from the approved team base and
        # a syntactically valid public ID; malformed technical IDs/UUIDs stay
        # out of the public message.
        raw_pid = item.get("public_id")
        public_id = (
            str(raw_pid)
            if raw_pid is not None
            and PUBLIC_ID_RE.fullmatch(str(raw_pid))
            and not _is_technical(raw_pid)
            else None
        )
        url = task_url(team_base, public_id) if links_verified and public_id else None
        raw_title = str(item.get("title") or "")
        if _is_technical(raw_title):
            raw_title = ""
        base = {
            "task_uuid": uuid,
            "public_id": public_id,
            "title": raw_title,
            "url": url,
            "merge_code": item.get("merge_code"),
        }
        if not eligible:
            no_address += 1
        for key, (tid, name) in known.items():
            ready = tid in eligible
            if ready:
                delivery = (
                    pair_deliveries.get((tid, uuid), "prepared")
                    if pair_deliveries is not None
                    else deliveries.get(tid, "prepared")
                )
            else:
                delivery = "prepared"
            ans = answers.get((tid, uuid)) if ready else None
            status = ans.get("status") if ans else None
            valid = status in LABELS
            comment = (ans.get("comment") if ans else None) or (
                comments.get((tid, uuid)) if ready else None
            )
            if delivery == "delivered":
                code = "answered" if valid else "partially_answered" if comment else "no_response"
            elif delivery == "delivery_unknown":
                code = "delivery_unknown"
            elif delivery == "not_delivered":
                code = "not_delivered"
            else:
                code = "not_polled"
            row = {
                **base,
                "assignee": name,
                "person_key": key,
                "delivery": delivery,
                "status_code": code,
                "status_label": LABELS.get(status),
                "answer_status": status if valid else None,
                "comment": comment,
                "comment_only": bool(comment and not valid),
                "state": code if delivery == "delivered" else None,
                "eligible": ready,
                "uncertainty": (
                    "conflicting_assignment" if conflict else uncertainty_by_key.get(key)
                ),
            }
            rows.append(row)
            if ready:
                rec = recipients.setdefault(
                    tid,
                    {"name": name, "delivery": delivery, "total": 0, "answered": 0, "partial": 0},
                )
                rank = {"prepared": 0, "not_delivered": 1, "delivery_unknown": 2, "delivered": 3}
                if rank.get(delivery, 0) > rank.get(rec["delivery"], 0):
                    rec["delivery"] = delivery
                if delivery == "delivered":
                    rec["total"] += 1
                    rec["answered"] += int(valid)
                    rec["partial"] += int(not valid and bool(comment))
        if not known:
            # Only explicit UNASSIGNED with no evidence proves no assignee.
            # Revoked/unavailable/conflicting evidence must not become unassigned.
            unassigned = (
                all(i.get("merge_code") == "UNASSIGNED" for i in copies)
                and not refs
                and not conflict
                and not unmapped_native
            )
            rows.append(
                {
                    **base,
                    "assignee": "" if unassigned else "Имя ответственного не установлено",
                    "person_key": None,
                    "delivery": "prepared",
                    "state": None,
                    "status_code": "unassigned" if unassigned else "not_polled",
                    "status_label": None,
                    "answer_status": None,
                    "comment": None,
                    "eligible": False,
                    "uncertainty": ("conflicting_assignment" if conflict else None),
                }
            )
    for rec in recipients.values():
        d = rec["delivery"]
        rec["status"] = (
            "delivery_unknown"
            if d == "delivery_unknown"
            else "not_delivered"
            if d == "not_delivered"
            else "not_polled"
            if d != "delivered"
            else "answered"
            if rec["answered"] == rec["total"]
            else "partially_answered"
            if rec["answered"] or rec["partial"]
            else "no_response"
        )
    counts = Counter(r["status_code"] for r in rows)
    rcounts = Counter(r["status"] for r in recipients.values())
    counters = {
        "tasks": len(grouped),
        "assignments": sum(r["eligible"] for r in rows),
        "tasks_without_address": no_address,
        "recipients": len(recipients),
        "delivered_recipients": sum(r["delivery"] == "delivered" for r in recipients.values()),
        "delivered_assignments": sum(r["eligible"] and r["delivery"] == "delivered" for r in rows),
        "answered_assignments": counts["answered"],
        "recipients_by_status": {k: rcounts[k] for k in REC_STATES},
        "rows_by_status": {k: counts[k] for k in (*REC_STATES, "unassigned")},
    }
    return {
        "schema_version": 2,
        "cycle_date": cycle_date,
        "frozen_at": frozen_at,
        "frozen_at_msk": frozen_at_msk,
        "plan_checksum": plan.get("checksum"),
        "links_verified": links_verified,
        "card_notes": card_notes,
        "counters": counters,
        "rows": rows,
        "recipients_private": [{"tg_user_id": tid, **r} for tid, r in sorted(recipients.items())],
    }


def _is_delivered(row):
    """Old frozen snapshots may omit delivery; status still proves a response."""
    d = row.get("delivery")
    if d is None:
        return row.get("status_code") in ("answered", "partially_answered", "no_response")
    return d == "delivered"


def _section(rows):
    if any(
        _is_delivered(r)
        and (
            r.get("status_code") in ("answered", "partially_answered")
            or r.get("status_label")
            or r.get("comment")
        )
        for r in rows
    ):
        return "Ответы получены"
    if any(_is_delivered(r) for r in rows):
        return "Без ответа"
    if all(r.get("status_code") == "unassigned" for r in rows):
        return "Без ответственного"
    return "Не удалось опросить"


def _line(r):
    code = r.get("status_code")
    status = r.get("status_label")
    if code == "unassigned":
        return None
    if code == "answered":
        label = status or "Ответ получен"
    elif code == "no_response":
        label = "опрос доставлен, ответа нет"
    elif code == "partially_answered" and not status:
        label = "комментарий без статуса"
    elif code == "partially_answered":  # old frozen snapshot: preserve actual status
        label = status
    elif code == "delivery_unknown":
        label = "доставка не подтверждена"
    elif code == "not_delivered":
        label = "опрос не доставлен"
    else:
        label = "опрос не отправлен"
    if status and code not in ("answered", "partially_answered"):
        label = f"{status} · {label}"
    uncertainty = r.get("uncertainty")
    if uncertainty == "conflicting_assignment":
        label = f"{label} · источники расходятся"
    elif uncertainty == "ambiguous_assignment":
        label = f"{label} · несколько кандидатов"
    elif uncertainty == "unconfirmed_identity":
        label = f"{label} · принадлежность имени не подтверждена"
    return [str(r.get("assignee") or "Имя ответственного не установлено"), " — ", bold(label)]


def _summary_units(snapshot):
    grouped = OrderedDict()
    for r in snapshot["rows"]:
        rs = grouped.setdefault(r["task_uuid"], [])
        if not any(x.get("person_key") == r.get("person_key") for x in rs):
            rs.append(r)
    date_line = f"{_day(snapshot.get('cycle_date'))} · ответы до 21:30 МСК"
    header = [heading("Поручения к собранию", 1), para(date_line)]
    delivered = [r for rs in grouped.values() for r in rs if _is_delivered(r)]
    answered = sum(bool(r.get("status_label")) for r in delivered)
    n_recipients = len({r.get("person_key") for r in delivered if r.get("person_key")})
    tasks_word = _plural(len(grouped), "поручение", "поручения", "поручений")
    people_word = _plural(
        n_recipients, "участник опрошен", "участника опрошены", "участников опрошено"
    )
    answer_word = _plural(answered, "ответ", "ответа", "ответов")
    header += [
        para(bold(f"{len(grouped)} {tasks_word} · {n_recipients} {people_word}")),
        para(f"{answered} {answer_word} из {len(delivered)} доставленных назначений"),
        divider(),
    ]
    units = []
    buckets = {
        s: []
        for s in ("Ответы получены", "Без ответа", "Не удалось опросить", "Без ответственного")
    }
    for rs in grouped.values():
        buckets[_section(rs)].append(rs)
    buckets["Ответы получены"].sort(
        key=lambda rs: not any(r.get("status_label") == "Есть препятствие" for r in rs)
    )
    for section, cards in buckets.items():
        if not cards:
            continue
        head_blocks = [heading(section)]
        shared_unsent = section == "Не удалось опросить" and all(
            row.get("status_code") == "not_polled"
            and row.get("assignee") not in (None, "", "Имя ответственного не установлено")
            and not row.get("comment")
            and not row.get("status_label")
            for rs in cards
            for row in rs
        )
        if shared_unsent:
            head_blocks.append(para("Имя известно из YouGile, опрос не отправлен:"))
        units.append({"blocks": head_blocks, "section": section, "opens_section": True})
        card_notes = snapshot.get("card_notes") or {}
        links_verified = snapshot.get("links_verified") is True
        note_text = {
            "conflicting_assignment": "Источники расходятся: назначение не подтверждено.",
            "ambiguous_assignment": "Несколько кандидатов: назначение не подтверждено.",
            "unresolved_native": "Есть назначение без подтверждённого имени; опрос не отправлен.",
        }
        for rs in cards:
            first = rs[0]
            url = first.get("url") if links_verified else None
            title = title_link(first.get("title"), url, first.get("public_id"))
            notes: list[dict] = []
            for code in card_notes.get(first.get("task_uuid"), []):
                phrase = note_text.get(code)
                if phrase and phrase not in visible_text(notes):
                    notes.append(para(phrase))
            if section == "Без ответственного":
                card = [para(title), *notes]
                units.append({"blocks": card, "section": section})
            elif shared_unsent:
                card = [
                    para([title, " — ", ", ".join(str(r["assignee"]) for r in rs)]),
                    *notes,
                ]
                units.append({"blocks": card, "section": section})
            elif section == "Не удалось опросить" and len(rs) == 1 and not first.get("comment"):
                card = [para([title, " — ", *_line(first)]), *notes]
                units.append({"blocks": card, "section": section})
            else:
                title_block = para(title)
                card_title_blocks = [title_block, *notes]
                units.append({"blocks": card_title_blocks, "section": section})
                for r in rs:
                    line = _line(r)
                    row_blocks: list[dict] = []
                    line_block = None
                    if line:
                        line_block = para(line)
                        row_blocks.append(line_block)
                    if r.get("comment"):
                        row_blocks.append(quote(r["comment"]))
                    if not row_blocks:
                        continue
                    continue_ctx = [title_block, *([line_block] if line_block is not None else [])]
                    units.append(
                        {
                            "blocks": row_blocks,
                            "section": section,
                            "repeat": card_title_blocks,
                            "continue_repeat": continue_ctx,
                        }
                    )
    footer = [
        divider(),
        para(
            "Сводка ответов, а не итог собрания. Статусы участников не изменяют карточки YouGile."
        ),
    ]
    return header, units, footer, date_line


def render_summary_rich(snapshot):
    header, units, footer, _date_line = _summary_units(snapshot)
    blocks = list(header)
    for unit in units:
        blocks += list(unit["blocks"])
    blocks += footer
    return rich(blocks)


def render_summary_messages(snapshot):
    """Return one message normally; split deterministically when over limits."""
    from ..publication_delivery import pack_units

    header, units, footer, date_line = _summary_units(snapshot)
    return pack_units(
        header,
        units,
        footer,
        continuation_factory=lambda tag: [
            heading(f"Поручения к собранию — продолжение {tag}", 1),
            para(date_line),
        ],
    )


def render_summary_plain(snapshot):
    return visible_text(render_summary_rich(snapshot)) + "\n"
