"""Пилот ГорСек 0.2.0 на YouGile: оркестрация A/B на существующем ядре.

Контур A — протокол нового собрания (реальный read-only MCP-источник,
MeetingBuilder + Rich-рендерер). Контур B — персональные опросы, напоминания
и сводка (SurveyPlanner, identity/delivery gate, существующий BotApi).
Все границы времени — Europe/Moscow через инжектируемый Clock.

Сетевой код Telegram живёт в tg/api.py; YouGile — в yougile/mcp_source.py.
Здесь только вызовы этих адаптеров и долговечные переходы состояния.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .storage import Repo, parse_iso

log = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")
PILOT_DATE_DEFAULT = date(2026, 12, 22)

STATUS_LABELS = {
    "done": "Готово",
    "in_progress": "В работе",
    "postponed": "Отложено",
    "blocked": "Есть препятствие",
}
CB_STATUS = {"d": "done", "w": "in_progress", "o": "postponed", "b": "blocked"}
STATUS_CB = {v: k for k, v in CB_STATUS.items()}
STATUS_ORDER = ("d", "w", "o", "b")


class PilotModeError(ValueError):
    pass


def cycle_bounds(meeting_date: date) -> dict[str, datetime]:
    """Нормативные границы цикла (ТЗ §4), всегда Europe/Moscow."""
    if meeting_date.weekday() != 1:
        raise ValueError("meeting_date must be Tuesday")
    wed = meeting_date + timedelta(days=1)
    return {
        "day_start": datetime.combine(meeting_date, time(0, 0), MSK),
        "survey": datetime.combine(meeting_date, time(12, 0), MSK),
        "reminder": datetime.combine(meeting_date, time(18, 0), MSK),
        "deadline": datetime.combine(meeting_date, time(21, 30), MSK),
        "summary_until": datetime.combine(wed, time(0, 0), MSK),
        "protocol": datetime.combine(wed, time(6, 0), MSK),
        "protocol_retry_until": datetime.combine(wed, time(12, 0), MSK),
    }


def action_key(kind: str, meeting_date: date, target: str) -> str:
    """Стабильный ключ внешнего действия: без версии алгоритма/рендера."""
    return f"yougile:{meeting_date.isoformat()}:{kind}:{target}"


def _poll_key_target(tid: int, version: int) -> str:
    """Цель ключа опроса: v1 совместима со старыми ключами, v2+ изолирована."""
    return str(tid) if version <= 1 else f"{tid}:v{version}"


def _poll_version_from_action_key(akey: str) -> int:
    pos = akey.rfind(":v")
    if pos != -1:
        tail = akey[pos + 2 :]
        if tail.isdigit():
            return int(tail)
    return 1


def _py_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _msk_iso(dt: datetime) -> str:
    return dt.astimezone(MSK).isoformat()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _finite_json_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("non-finite JSON number")
    return result


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key: {key}")
        out[key] = value
    return out


def _strict_dm_ok(value: Any) -> bool:
    """Строгий can_dm: только подтверждённое 1/True; 0, строки и иное — нет."""
    if value is True:
        return True
    return isinstance(value, int) and not isinstance(value, bool) and value == 1


def _parse_frozen_plan(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Strict parse of frozen plan_json. Returns (payload, error_reason)."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "empty-plan"
    try:
        data = json.loads(
            raw,
            parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)),
            parse_float=lambda x: _finite_json_float(x),
            object_pairs_hook=_no_duplicate_keys,
        )
    except (TypeError, ValueError, RecursionError):
        return None, "not-json"
    if not isinstance(data, dict):
        return None, "bad-shape"
    return data, None


def _is_plain_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _plan_checksum(data: dict) -> str:
    from .yougile.snapshots import content_sha256

    return content_sha256({k: v for k, v in data.items() if k != "checksum"})


def _plan_counters(items: list, selection: list, excluded: list, recipients: int) -> dict:
    """Одни и те же счётчики при заморозке и проверке сохранённого плана."""
    counters = {
        "cards_considered": len(selection),
        "tasks_selected": len(items),
        "assignments": 0,
        "delivery_eligible_assignments": 0,
        "deliverable_tasks": 0,
        "unrecognized": 0,
        "unassigned": 0,
        "conflicts": 0,
        "excluded_by_selector": len(excluded),
        "eligible_recipients": recipients,
        "polls_prepared": recipients,
    }
    for item in items:
        assignments = item["assignments"]
        eligible = sum(a["delivery_eligible"] for a in assignments)
        counters["assignments"] += len(assignments)
        counters["delivery_eligible_assignments"] += eligible
        counters["deliverable_tasks"] += int(eligible > 0)
        reasons = [item.get("merge_code"), *(a.get("excluded_reason") for a in assignments)]
        if any(r in ("CONFLICTING_ASSIGNMENT", "ASSIGNMENT_SOURCE_INCOMPLETE") for r in reasons):
            counters["conflicts"] += 1
        elif item.get("merge_code") == "UNASSIGNED":
            counters["unassigned"] += 1
        elif any(
            a.get("excluded_reason") in ("UNRESOLVED", "AMBIGUOUS")
            or a["identity_status"] in ("unresolved", "ambiguous")
            for a in assignments
        ):
            counters["unrecognized"] += 1
    return counters


def _validate_frozen_plan(
    data: Any, expected_date: str | None = None, expected_version: int | None = None,
    expected_checksum: str | None = None,
) -> str | None:
    """Frozen-plan structural validation (H08). Returns reason code or None."""
    if not isinstance(data, dict):
        return "bad-shape"
    if data.get("kind") != "surveys_plan":
        return "bad-shape"
    if data.get("source_complete") is not True:
        return "incomplete-plan"
    ver = data.get("plan_version")
    if not _is_plain_int(ver) or ver < 1:
        return "bad-version"
    if expected_version is not None and ver != expected_version:
        return "version-mismatch"
    mdate = data.get("meeting_date")
    if not isinstance(mdate, str) or not mdate.strip():
        return "bad-shape"
    if expected_date is not None and mdate != expected_date:
        return "date-mismatch"
    checksum = data.get("checksum")
    if not isinstance(checksum, str) or len(checksum) != 64 or any(
        c not in "0123456789abcdef" for c in checksum
    ):
        return "bad-checksum"
    items = data.get("items")
    counters = data.get("counters")
    if not isinstance(items, list) or not isinstance(counters, dict):
        return "bad-shape"
    selection = data.get("selection_rows")
    excluded = data.get("excluded")
    if not isinstance(selection, list) or not isinstance(excluded, list):
        return "bad-shape"
    if expected_checksum is not None and checksum != expected_checksum:
        return "bad-checksum"
    try:
        # При повторной выдаче неизменного плана v1 версия опроса могла
        # измениться отдельно. Требуем обе сохранённые суммы и полное
        # совпадение исходного содержимого, кроме проверенной версии.
        if checksum != _plan_checksum(data) and not (
            ver > 1 and ver == expected_version and checksum == expected_checksum
            and checksum == _plan_checksum({**data, "plan_version": 1})
        ):
            return "bad-checksum"
    except (ValueError, RecursionError):
        return "bad-checksum"
    items_by_uuid: dict[str, dict[str, Any]] = {}
    eligible_pairs: set[tuple[int, str]] = set()
    for it in items:
        if not isinstance(it, dict):
            return "bad-shape"
        tid = it.get("task_uuid")
        if not isinstance(tid, str) or not tid.strip() or tid in items_by_uuid:
            return "bad-shape"
        if not isinstance(it.get("title"), str):
            return "bad-shape"
        for k in ("public_id", "column_title", "url"):
            if k not in it or (it[k] is not None and not isinstance(it[k], str)):
                return "bad-shape"
        if not isinstance(it.get("assignees"), list):
            return "bad-shape"
        for person in it["assignees"]:
            if not isinstance(person, dict) or not isinstance(person.get("status"), str):
                return "bad-shape"
            pid = person.get("member_tg_id")
            if pid is not None and not _is_plain_int(pid):
                return "bad-shape"
            for k in ("raw_name", "member_display_name"):
                if person.get(k) is not None and not isinstance(person[k], str):
                    return "bad-shape"
        assigns = it.get("assignments")
        if not isinstance(assigns, list):
            return "bad-shape"
        for a in assigns:
            if not isinstance(a, dict):
                return "bad-shape"
            if "delivery_eligible" not in a or not isinstance(a.get("delivery_eligible"), bool):
                return "bad-shape"
            if "admitted" not in a or (
                a.get("admitted") is not None and not isinstance(a.get("admitted"), bool)
            ):
                return "bad-shape"
            if "can_dm" not in a or (
                a.get("can_dm") is not None and not isinstance(a.get("can_dm"), bool)
            ):
                return "bad-shape"
            if not isinstance(a.get("identity_status"), str) or not a["identity_status"].strip():
                return "bad-shape"
            uid = a.get("tg_user_id")
            if uid is not None and (not _is_plain_int(uid) or uid <= 0):
                return "bad-shape"
            if a["delivery_eligible"]:
                if not _is_plain_int(uid) or uid <= 0 or not a["admitted"] or not a["can_dm"]:
                    return "bad-shape"
                if (uid, tid) in eligible_pairs:
                    return "bad-shape"
                eligible_pairs.add((uid, tid))
        items_by_uuid[tid] = it
    ready = data.get("ready_recipients")
    if not isinstance(ready, list):
        return "bad-shape"
    seen_ready: set[int] = set()
    ready_pairs: set[tuple[int, str]] = set()
    for rec in ready:
        if not isinstance(rec, dict):
            return "bad-shape"
        uid = rec.get("tg_user_id")
        if not _is_plain_int(uid) or uid <= 0 or uid in seen_ready:
            return "bad-shape"
        seen_ready.add(uid)
        ritems = rec.get("items")
        if not isinstance(ritems, list) or not ritems:
            return "bad-shape"
        for ri in ritems:
            if not isinstance(ri, dict):
                return "bad-shape"
            tid = ri.get("task_uuid")
            if not isinstance(tid, str) or tid not in items_by_uuid:
                return "bad-shape"
            orig = items_by_uuid[tid]
            for k in ("public_id", "title", "column_title", "url"):
                if k not in ri or ri[k] != orig[k]:
                    return "bad-shape"
            if (uid, tid) in ready_pairs:
                return "bad-shape"
            ready_pairs.add((uid, tid))
    if ready_pairs != eligible_pairs:
        return "bad-shape"
    if any(not isinstance(r, dict) or not isinstance(r.get("task_uuid"), str) for r in selection):
        return "bad-shape"
    selected = [r["task_uuid"] for r in selection if r.get("selection") == "selected"]
    if len(selected) != len(items) or set(selected) != items_by_uuid.keys():
        return "bad-selection"
    if sum(r.get("selection") == "excluded" for r in selection) != len(excluded):
        return "bad-selection"
    for key, count in _plan_counters(items, selection, excluded, len(ready)).items():
        if not _is_plain_int(counters.get(key)) or counters[key] != count:
            return "bad-counters"
    return None


def _pid_alive(pid: Any) -> bool:
    """Жив ли процесс-владелец действия (защита от перехвата чужой отправки)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _write_private(path: Path, content: str) -> None:
    """Атомарная запись приватного артефакта (файл 0600, каталог 0700)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
    finally:
        with contextlib.suppress(OSError):
            if tmp.exists():
                tmp.unlink()


class _SimpleMember:
    """Строгий вид записи реестра для Q5 IdentityResolver."""

    def __init__(self, row: Any):
        self.tg_user_id = row["tg_user_id"]
        self.display_name = row["display_name"]
        try:
            variants = json.loads(row["name_variants"] or "[]")
        except (TypeError, ValueError):
            variants = []
        self.all_names = [v for v in variants if isinstance(v, str) and v.strip()]
        self.membership_state = row["membership_state"]
        # can_dm=1 — подтверждённая доставка; 0/иное — свидетельства нет (None).
        self.can_dm = True if _strict_dm_ok(row["can_dm"]) else None


class _PollMember:
    """Текущая проверка допуска перед фактической доставкой (ТЗ §7)."""

    def __init__(self, row: Any):
        from .domain import MembershipState

        self.tg_user_id = row["tg_user_id"]
        raw = row["membership_state"]
        try:
            self.membership_state = MembershipState(str(raw))
        except ValueError:
            self.membership_state = None
        self.can_dm = True if _strict_dm_ok(row["can_dm"]) else None


class YougilePilot:
    """Долговечный оркестратор пилота. Один экземпляр на процесс."""

    def __init__(
        self,
        repo: Repo,
        api: Any,
        settings: Any,
        clock: Any,
        *,
        source_factory: Callable[[], Any] | None = None,
        config: Any | None = None,
    ):
        self.repo = repo
        self.api = api
        self.settings = settings
        self.clock = clock
        self.mode = getattr(settings, "yougile_mode", "legacy")
        self.pilot_date = date.fromisoformat(getattr(settings, "yougile_pilot_date", "2026-12-22"))
        self.bounds = cycle_bounds(self.pilot_date)
        self.recurring = bool(getattr(settings, "yougile_recurring", False))
        self.sync_cycle()
        self.a_enabled = bool(getattr(settings, "yougile_a_enabled", True))
        self.b_enabled = bool(getattr(settings, "yougile_b_enabled", True))
        self.artifacts_dir = Path(getattr(settings, "yougile_artifacts_dir", "data/yougile"))
        self.source_factory = source_factory
        self.config = config
        # H03: один экран на пользователя/версию — сериализация edit/refresh.
        self._ui_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._source: Any | None = None
        if self.config is None:
            from .yougile.config import YouGileConfig

            self.config = YouGileConfig()

    # ==== окно ответственности ====
    def sync_cycle(self, now: datetime | None = None) -> None:
        """Выбрать календарный цикл МСК (вторник текущей недели) в recurring-режиме."""
        if not self.recurring or self.mode == "legacy":
            return
        if now is None:
            try:
                now = self.clock.now()
            except Exception:  # noqa: BLE001
                return
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        local = now.astimezone(MSK)
        days_since_tue = (local.weekday() - 1) % 7
        target = local.date() - timedelta(days=days_since_tue)
        if target != self.pilot_date:
            self.pilot_date = target
            self.bounds = cycle_bounds(target)

    def in_window(self, now: datetime) -> bool:
        """Пилот отвечает за цикл с 00:00 вторника до конца окна протокола."""
        local = now.astimezone(MSK)
        return self.bounds["day_start"] <= local <= self.bounds["protocol_retry_until"]

    def owns_scheduler(self, now: datetime) -> bool:
        """В не-legacy режиме legacy-планировщик не должен слать дубли.

        Подавление длится от 00:00 вторника пилота до 22:00 следующего
        вторника: так legacy не создаёт запоздавшую сессию пропущенного
        цикла и не дублирует его, а со следующего штатного старта (вт 22:00)
        продолжает обычную работу.
        """
        if self.mode == "legacy":
            return False
        if self.recurring:
            return True
        local = now.astimezone(MSK)
        resume = self.bounds["day_start"] + timedelta(days=7, hours=22)
        # До 00:00 вторника пилота legacy работает как обычно (не гасим чужие
        # функции бота раньше времени); подавление — только на окно цикла.
        return self.bounds["day_start"] <= local < resume

    def cycle_date_str(self) -> str:
        return self.pilot_date.isoformat()

    def _fresh_now(self, now: datetime) -> datetime:
        """Свежий момент с учётом продвинувшегося Clock (не раньше переданного)."""
        try:
            t = self.clock.now()
        except Exception:  # noqa: BLE001
            return now
        if t.tzinfo is None:
            from datetime import UTC as _UTC

            t = t.replace(tzinfo=_UTC)
        return t if t > now else now

    def _art_dir(self) -> Path:
        return self.artifacts_dir / f"cycle-{self.pilot_date.isoformat()}"

    # ==== источник ====
    def _open_source(self) -> Any:
        if self._source is not None:
            return self._source
        if self.source_factory is not None:
            self._source = self.source_factory()
        else:
            from .yougile.mcp_source import MCPSource

            src = MCPSource.from_env()
            src.initialize()
            self._source = src
        return self._source

    def reset_source(self) -> None:
        self._source = None

    # ==== БД: цикл ====
    def _cycle_row(self) -> Any | None:
        return self.repo.conn.execute(
            "SELECT * FROM yougile_cycles WHERE cycle_date=?", (self.cycle_date_str(),)
        ).fetchone()

    def _ensure_cycle(self, now: datetime) -> Any:
        d = self.cycle_date_str()
        with self.repo.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO yougile_cycles(cycle_date, mode, created_at, updated_at)"
                " VALUES(?,?,?,?)",
                (d, self.mode, _py_iso(now), _py_iso(now)),
            )
        return self._cycle_row()

    def _update_cycle(self, now: datetime, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = _py_iso(now)
        keys = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [self.cycle_date_str()]
        with self.repo.tx() as c:
            c.execute(f"UPDATE yougile_cycles SET {keys} WHERE cycle_date=?", vals)

    # ==== планирование ====
    def _roster(self) -> list[_SimpleMember]:
        rows = self.repo.conn.execute(
            "SELECT * FROM members WHERE tg_user_id > 0 ORDER BY tg_user_id"
        ).fetchall()
        return [_SimpleMember(r) for r in rows]

    def _user_map(self) -> dict[str, int]:
        path = getattr(self.settings, "yougile_user_map", None)
        if not path:
            return {}
        p = Path(path)
        if not p.exists():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            str(k): v for k, v in data.items() if isinstance(v, int) and not isinstance(v, bool)
        }

    def _build_plan(self, now: datetime) -> tuple[Any, dict]:
        from .surveys.identity import IdentityResolver
        from .surveys.planning import SurveyPlanner, ready_groups

        src = self._open_source()
        res = src.list_open_tasks()
        tasks = list(res.items)
        stickers = []
        with contextlib.suppress(Exception):
            stickers = list(src.list_stickers().items)
        roster = self._roster()
        resolver = IdentityResolver(roster, yougile_user_map=self._user_map())
        planner = SurveyPlanner(resolver=resolver, config=self.config)
        cycle_id = f"c-{self.cycle_date_str()}"
        plan, _sel = planner.build_plan(
            tasks,
            cycle_id=cycle_id,
            meeting_date=self.cycle_date_str(),
            collected_at=_py_iso(now),
            roster_version=f"repo-members:{len(roster)}",
            snapshot_checksum=self._tasks_checksum(tasks, stickers),
            page_complete=bool(res.complete),
        )
        plan.dry_run = self.mode == "shadow"
        plan.actual_delivery = False
        ready, conflicts = ready_groups(plan)
        for cf in conflicts:
            plan.diagnostics.append(cf)
        payload = self._plan_payload(plan, ready, now)
        payload["source_complete"] = bool(res.complete)
        payload["checksum"] = _plan_checksum(payload)
        return plan, payload

    @staticmethod
    def _tasks_checksum(tasks: list, stickers: list) -> str:
        body = {
            "tasks": sorted(
                (
                    {
                        "uuid": t.uuid,
                        "public_id": t.public_id,
                        "title": t.title,
                        "column": t.column_id,
                        "completed": t.completed,
                        "archived": t.archived,
                        "assignee_user_ids": list(t.assignee_user_ids),
                        "stickers": dict(sorted(t.stickers.items())),
                    }
                    for t in tasks
                ),
                key=lambda x: x["uuid"],
            ),
            "stickers": sorted(
                ({"uuid": s.uuid, "title": s.title} for s in stickers), key=lambda x: x["uuid"]
            ),
        }
        return _sha256_text(json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False))

    def _plan_payload(self, plan: Any, ready: dict[int, list], now: datetime) -> dict:
        items = []
        for it in plan.items:
            items.append(
                {
                    "task_uuid": it.task_uuid,
                    "public_id": it.public_id,
                    "title": it.title,
                    "url": it.url,
                    "column_title": it.column_title,
                    "assignees": [
                        {
                            "raw_name": p.raw_name,
                            "member_tg_id": p.member_tg_id,
                            "member_display_name": p.member_display_name,
                            "status": p.status.value,
                        }
                        for p in it.assignees
                    ],
                    "assignments": [
                        {
                            "tg_user_id": a.tg_user_id,
                            "identity_status": a.identity_status,
                            "admitted": a.admitted,
                            "can_dm": a.can_dm,
                            "delivery_eligible": a.delivery_eligible,
                            "excluded_reason": a.excluded_reason,
                            "source_kind": a.source_kind,
                        }
                        for a in it.assignments
                    ],
                    "merge_code": it.merge_code,
                    "selection_code": it.selection_code,
                }
            )
        counters = _plan_counters(items, plan.selection_rows, plan.excluded, len(ready))
        return {
            "kind": "surveys_plan",
            "cycle_id": plan.cycle_id,
            "plan_version": plan.version,
            "meeting_date": plan.meeting_date,
            "status": plan.status,
            "dry_run": plan.dry_run,
            "actual_delivery": False,
            "rules_version": plan.rules_version,
            "snapshot_checksum": plan.snapshot_checksum,
            "roster_version": plan.roster_version,
            "collected_at": _py_iso(now),
            "counters": counters,
            "items": items,
            "selection_rows": list(plan.selection_rows),
            "excluded": list(plan.excluded),
            "unmapped_report": list(plan.unmapped_report),
            "diagnostics": list(plan.diagnostics),
            "ready_recipients": [
                {
                    "tg_user_id": tid,
                    "items": [
                        {
                            "task_uuid": it.task_uuid,
                            "public_id": it.public_id,
                            "title": it.title,
                            "url": it.url,
                            "column_title": it.column_title,
                        }
                        for it in its
                    ],
                }
                for tid, its in sorted(ready.items())
            ],
        }

    def _has_frozen_plan(self, row: Any) -> bool:
        """Потерянный JSON при наличии следов заморозки тоже требует проверки."""
        return row is not None and (
            row["plan_json"] is not None
            or row["plan_checksum"] is not None
            or row["plan_frozen_at"] is not None
            or self.repo.conn.execute(
                "SELECT 1 FROM yougile_polls WHERE cycle_date=? LIMIT 1",
                (self.cycle_date_str(),),
            ).fetchone() is not None
        )

    async def _freeze_plan(self, now: datetime) -> None:
        row = self._cycle_row()
        if row is None:
            return
        if isinstance(row["plan_json"], str) and row["plan_json"].strip():
            return
        if self._has_frozen_plan(row):
            # H13: пустой/пробельный plan_json при признаках заморозки —
            # повреждение; не перезамораживаем и не смешиваем планы.
            self._update_cycle(now, protocol_meta=json.dumps({"plan_error": "CORRUPTED_PLAN"}))
            self.repo.log("yougile_plan_corrupted", f"cycle={self.cycle_date_str()}")
            return
        try:
            _plan, payload = self._build_plan(now)
        except Exception as exc:  # noqa: BLE001
            log.warning("yougile plan: источник недоступен: %s", type(exc).__name__)
            self._update_cycle(now, protocol_meta=json.dumps({"plan_error": type(exc).__name__}))
            return
        if not payload.get("source_complete"):
            # неполный список задач не замораживается (частичный план не должен
            # выглядеть полным и порождать рассылку по усечённому набору)
            self._update_cycle(now, protocol_meta=json.dumps({"plan_error": "SOURCE_INCOMPLETE"}))
            flag = f"yougile_plan_incomplete:{self.cycle_date_str()}"
            if self.repo.meta_get(flag) != "1":
                self.repo.log("yougile_plan_source_incomplete", f"cycle={self.cycle_date_str()}")
                self.repo.meta_set(flag, "1")
            return
        serialized = json.dumps(payload, ensure_ascii=False, indent=1, allow_nan=False)
        _write_private(self._art_dir() / "plan.json", serialized)
        ready = payload["ready_recipients"]
        plan_ver = int(payload.get("plan_version") or 1)
        with self.repo.tx() as c:
            cur = c.execute(
                "UPDATE yougile_cycles SET plan_json=?, plan_checksum=?, plan_frozen_at=?,"
                " plan_version=?, updated_at=? WHERE cycle_date=? AND plan_json IS NULL"
                " AND plan_checksum IS NULL AND plan_frozen_at IS NULL",
                (
                    serialized,
                    payload["checksum"],
                    _py_iso(now),
                    plan_ver,
                    _py_iso(now),
                    self.cycle_date_str(),
                ),
            )
            if cur.rowcount != 1:
                return
            for rec in ready:
                tid = int(rec["tg_user_id"])
                items_json = json.dumps(rec["items"], ensure_ascii=False, allow_nan=False)
                c.execute(
                    "INSERT OR IGNORE INTO yougile_polls"
                    "(cycle_date, tg_user_id, version, items_json, state, created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (
                        self.cycle_date_str(),
                        tid,
                        plan_ver,
                        items_json,
                        "prepared",
                        _py_iso(now),
                        _py_iso(now),
                    ),
                )
                # Ledger действий создаётся и в shadow/hold (durable prepared):
                # иначе после переключения в pilot отправка не смогла бы atomically
                # claim-нуть действие; побочных эффектов сами prepared-строки не дают.
                akey = self._poll_action_key("survey", tid, plan_ver)
                c.execute(
                    "INSERT OR IGNORE INTO yougile_delivery"
                    "(action_key, cycle_date, kind, tg_user_id, state, payload_hash,"
                    " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        akey,
                        self.cycle_date_str(),
                        "survey",
                        tid,
                        "prepared",
                        _sha256_text(items_json),
                        _py_iso(now),
                        _py_iso(now),
                    ),
                )
        self.repo.log(
            "yougile_plan_frozen",
            f"cycle={self.cycle_date_str()} items={payload['counters']['tasks_selected']}"
            f" eligible={payload['counters']['eligible_recipients']}",
        )

    # ==== журнал действий ====
    def recover(self, now: datetime | None = None) -> None:
        """Однократное восстановление после старта процесса (до любых тиков).

        Любое действие, оставшееся в ``sending`` от предыдущего процесса,
        переводится в ``delivery_unknown`` (слепой повтор запрещён).
        """
        now = now or self.clock.now()
        self.sync_cycle(now)
        self._reconcile_unknown(now)
        self._sync_protocol_state_from_ledger(now)

    def _sync_protocol_state_from_ledger(self, now: datetime) -> None:
        row = self._cycle_row()
        if row is None:
            return
        chat_id = getattr(self.settings, "target_chat_id", None)
        if chat_id is None:
            return
        thread_id = getattr(self.settings, "target_thread_id", None)
        akey = action_key("protocol", self.pilot_date, f"{chat_id}:{thread_id}")
        lrow = self.repo.conn.execute(
            "SELECT state FROM yougile_delivery WHERE action_key=?", (akey,)
        ).fetchone()
        if lrow is None or lrow["state"] not in (
            "delivered",
            "delivery_unknown",
            "not_delivered",
            "rich_rejected",
        ):
            return
        if (row["protocol_state"] or "") in (
            "ready",
            "sending",
            "retry",
            "not_delivered",
        ) and (row["protocol_state"] or "") != lrow["state"]:
            self._update_cycle(now, protocol_state=lrow["state"])

    def _reconcile_unknown(self, now: datetime, *, stale_seconds: int | None = None) -> None:
        """Падение в состоянии sending = неоднозначный исход, не повтор.

        ``stale_seconds is None`` — принудительно все sending текущего цикла
        (рестарт/recover). Иначе — только строки старше порога, чтобы
        параллельный тик не оборвал активную отправку другого воркера.
        """
        cutoff_iso = (
            None if stale_seconds is None else _py_iso(now - timedelta(seconds=stale_seconds))
        )
        now_iso = _py_iso(now)
        with self.repo.tx() as c:
            if cutoff_iso is None:
                rows = c.execute(
                    "SELECT action_key, kind, tg_user_id, owner_pid FROM yougile_delivery"
                    " WHERE cycle_date=? AND state='sending'",
                    (self.cycle_date_str(),),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT action_key, kind, tg_user_id, owner_pid FROM yougile_delivery"
                    " WHERE cycle_date=? AND state='sending' AND updated_at < ?",
                    (self.cycle_date_str(), cutoff_iso),
                ).fetchall()
            for r in rows:
                # Живой процесс-владелец (другой воркер) — не трогаем его sending.
                if r["owner_pid"] is not None and _pid_alive(int(r["owner_pid"])):
                    continue
                c.execute(
                    "UPDATE yougile_delivery SET state='delivery_unknown',"
                    " last_error='crash_in_sending', owner_pid=NULL, claimed_key=NULL, updated_at=?"
                    " WHERE action_key=? AND state='sending'",
                    (now_iso, r["action_key"]),
                )
                if r["kind"] == "protocol":
                    c.execute(
                        "UPDATE yougile_cycles SET protocol_state='delivery_unknown',"
                        " updated_at=? WHERE cycle_date=?"
                        " AND protocol_state IN ('ready','sending')",
                        (now_iso, self.cycle_date_str()),
                    )
                if r["kind"] == "survey" and r["tg_user_id"] is not None:
                    c.execute(
                        "UPDATE yougile_polls SET state='delivery_unknown', updated_at=?"
                        " WHERE cycle_date=? AND version=? AND tg_user_id=?"
                        " AND state IN ('prepared','sending')",
                        (
                            now_iso,
                            self.cycle_date_str(),
                            _poll_version_from_action_key(r["action_key"]),
                            int(r["tg_user_id"]),
                        ),
                    )

    def _poll_action_key(self, kind: str, tid: int, version: int) -> str:
        return action_key(kind, self.pilot_date, _poll_key_target(int(tid), int(version)))

    def _active_plan_version(self) -> int:
        row = self.repo.conn.execute(
            "SELECT plan_version FROM yougile_cycles WHERE cycle_date=?",
            (self.cycle_date_str(),),
        ).fetchone()
        if row is None or row["plan_version"] is None:
            return 0
        return int(row["plan_version"])

    def _claim_action(self, akey: str, now: datetime) -> bool:
        """Атомарный prepared -> sending. True только у одного владельца."""
        with self.repo.tx() as c:
            row = c.execute(
                "SELECT state, attempts, not_before, kind, tg_user_id"
                " FROM yougile_delivery WHERE action_key=?",
                (akey,),
            ).fetchone()
            if row is None or row["state"] != "prepared":
                return False
            if row["not_before"] and datetime.fromisoformat(row["not_before"]) > now:
                return False
            cur = c.execute(
                "UPDATE yougile_delivery SET state='sending', attempts=attempts+1,"
                " owner_pid=?, claimed_key=NULL, updated_at=? WHERE action_key=? AND state='prepared'",
                (os.getpid(), _py_iso(now), akey),
            )
            if cur.rowcount != 1:
                return False
            if row["kind"] == "survey" and row["tg_user_id"] is not None:
                c.execute(
                    "UPDATE yougile_polls SET state='sending', send_started_at=?, updated_at=?"
                    " WHERE cycle_date=? AND version=? AND tg_user_id=?"
                    " AND state='prepared'",
                    (
                        _py_iso(now),
                        _py_iso(now),
                        self.cycle_date_str(),
                        _poll_version_from_action_key(akey),
                        int(row["tg_user_id"]),
                    ),
                )
            return True

    def _claimed_action(self, akey: str) -> Any:
        # Во время отправки миграция могла добавить суффикс версии. Старый
        # ключ действителен только для владельца незавершённой попытки.
        return self.repo.conn.execute(
            "SELECT * FROM yougile_delivery WHERE claimed_key=? AND state='sending' AND owner_pid=?"
            " UNION ALL SELECT * FROM yougile_delivery WHERE action_key=? LIMIT 1",
            (akey, os.getpid(), akey),
        ).fetchone()

    def _finish_action(
        self,
        akey: str,
        now: datetime,
        *,
        state: str,
        message_id: int | None = None,
        error: str | None = None,
        not_before: datetime | None = None,
        kind: str | None = None,
        tg_user_id: int | None = None,
        from_states: tuple[str, ...] = ("sending",),
    ) -> None:
        with self.repo.tx() as c:
            drow = self._claimed_action(akey)
            if drow is None:
                return
            akey = drow["action_key"]
            if kind is None:
                kind = drow["kind"]
            if tg_user_id is None and drow["tg_user_id"] is not None:
                tg_user_id = int(drow["tg_user_id"])
            placeholders = ",".join("?" for _ in from_states)
            if message_id is not None:
                cur = c.execute(
                    "UPDATE yougile_delivery SET state=?, message_id=?, last_error=?,"
                    " sent_at=?, owner_pid=NULL, claimed_key=NULL, updated_at=? WHERE action_key=? AND"
                    f" state IN ({placeholders})",
                    (
                        state,
                        message_id,
                        error,
                        _py_iso(now) if state == "delivered" else None,
                        _py_iso(now),
                        akey,
                        *from_states,
                    ),
                )
            else:
                if state == "prepared" and drow["not_before"]:
                    previous = parse_iso(drow["not_before"])
                    if previous is not None and (not_before is None or previous > not_before):
                        not_before = previous
                cur = c.execute(
                    "UPDATE yougile_delivery SET state=?, last_error=?, not_before=?,"
                    " owner_pid=NULL, claimed_key=NULL, updated_at=?"
                    f" WHERE action_key=? AND state IN ({placeholders})",
                    (
                        state,
                        error,
                        _py_iso(not_before) if not_before else None,
                        _py_iso(now),
                        akey,
                        *from_states,
                    ),
                )
            if cur.rowcount != 1:
                return  # чужое/терминальное состояние не перезаписываем
            if kind == "survey" and tg_user_id is not None:
                c.execute(
                    "UPDATE yougile_polls SET state=?, message_id=COALESCE(?, message_id),"
                    " delivered_at=CASE WHEN ?='delivered' THEN ? ELSE delivered_at END,"
                    " updated_at=? WHERE cycle_date=? AND version=? AND tg_user_id=?"
                    " AND state IN ('prepared','sending')",
                    (
                        state,
                        message_id,
                        state,
                        _py_iso(now),
                        _py_iso(now),
                        drow["cycle_date"],
                        _poll_version_from_action_key(akey),
                        int(tg_user_id),
                    ),
                )

    def _retry_or_fail(
        self, akey: str, now: datetime, exc: Exception, deadline: datetime | None
    ) -> str:
        now = self._fresh_now(now)
        status = int(getattr(exc, "status", 0) or 0)
        desc = str(getattr(exc, "description", "") or type(exc).__name__)
        desc_short = desc[:160]
        if status == 429:
            row = self._claimed_action(akey)
            attempts = int(row["attempts"]) if row else 0
            if attempts >= 3 or (deadline is not None and now >= deadline):
                self._finish_action(akey, now, state="not_delivered", error=f"429:{desc_short}")
                return "not_delivered"
            delay = 30
            with contextlib.suppress(Exception):
                import re

                m = re.search(r"retry_after[^0-9]*(\d+)", desc.lower())
                if m:
                    delay = max(5, min(int(m.group(1)), 86400))
            if deadline is not None and now + timedelta(seconds=delay) >= deadline:
                self._finish_action(akey, now, state="not_delivered", error=f"429:{desc_short}")
                return "not_delivered"
            self._finish_action(
                akey,
                now,
                state="prepared",
                error=f"429:{desc_short}",
                not_before=now + timedelta(seconds=delay),
            )
            return "retry"
        if 400 <= status < 500:
            self._finish_action(
                akey,
                now,
                state="not_delivered",
                error=f"{status}:{desc_short}",
                from_states=("sending", "prepared"),
            )
            return "not_delivered"
        # таймаут, сеть, 5xx: исход неизвестен, слепой повтор запрещён
        self._finish_action(akey, now, state="delivery_unknown", error=f"{status}:{desc_short}")
        return "delivery_unknown"

    # ==== допуск и экран опроса ====
    def _may_send(self, tg_id: int) -> bool:
        from .domain import MembershipState
        from .membership import is_admitted

        if not isinstance(tg_id, int) or isinstance(tg_id, bool) or tg_id <= 0:
            return False  # положительный Telegram ID обязателен на обоих этапах
        row = self.repo.conn.execute(
            "SELECT * FROM members WHERE tg_user_id=?", (tg_id,)
        ).fetchone()
        if row is None:
            return False
        m = _PollMember(row)
        admitted = is_admitted(m, getattr(self.settings, "admin_user_id", None))
        return bool(admitted and m.membership_state is MembershipState.ACTIVE and m.can_dm is True)

    @staticmethod
    def _callback_cycle() -> str:
        # ddmmyy (6 символов) — компактный namespace в пределах 64 байт
        return "221226"

    def _cycle_tag(self) -> str:
        return self.pilot_date.strftime("%d%m%y")

    def _poll_screen(
        self, items: list[dict], idx: int, answers: dict[str, dict], version: int = 1
    ) -> tuple[str, dict]:
        idx = max(0, min(idx, len(items) - 1))
        it = items[idx]
        pid = it.get("public_id") or it.get("task_uuid")
        ans = answers.get(it["task_uuid"])
        lines = [f"Открытые поручения: {len(items)}", ""]
        lines.append(f"{idx + 1} из {len(items)}")
        lines.append(it.get("title") or "Без названия")
        lines.append(f"YouGile: {pid}")
        lines.append(f"Состояние в YouGile: {it.get('column_title') or 'неизвестно'}")
        if it.get("url"):
            lines.append(f"Ссылка: {it['url']}")
        else:
            lines.append("Ссылка не подтверждена — показан публичный ID")
        if ans:
            lines.append("")
            lines.append(f"Твой ответ: {STATUS_LABELS.get(ans['status'], ans['status'])}")
            if ans.get("comment"):
                lines.append(f"Комментарий: {ans['comment']}")
        lines.append("")
        lines.append(
            "Отметь фактическое состояние кнопкой. Для комментария нажми "
            "«✏️ Комментарий» и пришли текст одним сообщением."
        )
        tag = self._cycle_tag()
        st_buttons = [
            {
                "text": STATUS_LABELS[CB_STATUS[c]],
                "callback_data": f"yg:s:{tag}:{idx}:{int(version)}:{c}",
            }
            for c in STATUS_ORDER
        ]
        rows = [st_buttons[:2], st_buttons[2:]]
        rows.append(
            [
                {
                    "text": "✏️ Комментарий",
                    "callback_data": f"yg:c:{tag}:{idx}:{int(version)}",
                }
            ]
        )
        nav = []
        if idx > 0:
            nav.append(
                {
                    "text": "◀ Назад",
                    "callback_data": f"yg:n:{tag}:{idx - 1}:{int(version)}",
                }
            )
        if idx + 1 < len(items):
            nav.append(
                {
                    "text": "Вперёд ▶",
                    "callback_data": f"yg:n:{tag}:{idx + 1}:{int(version)}",
                }
            )
        if nav:
            rows.append(nav)
        text = "\n".join(lines)
        if len(text) > 3900:
            text = text[:3870] + "\n… (текст сокращён для отображения)"
        return text, {"inline_keyboard": rows}

    def _answers_for(self, tg_id: int, version: int = 1) -> dict[str, dict]:
        rows = self.repo.conn.execute(
            "SELECT task_uuid, status, comment FROM yougile_answers"
            " WHERE cycle_date=? AND plan_version=? AND tg_user_id=?",
            (self.cycle_date_str(), version, tg_id),
        ).fetchall()
        return {r["task_uuid"]: {"status": r["status"], "comment": r["comment"]} for r in rows}

    def _read_frozen_plan(self, row: Any, *, poll: Any = None) -> tuple[dict | None, str | None]:
        """Одна проверка плана для опросов, напоминаний и сводки."""
        if row is None:
            return None, "missing-plan"
        data, err = _parse_frozen_plan(row["plan_json"])
        if data is None:
            return None, err
        version = row["plan_version"]
        if not _is_plain_int(version) or version < 1:
            return None, "bad-version"
        if poll is not None:
            if poll["cycle_date"] != row["cycle_date"] or poll["version"] != version:
                return None, "version-mismatch"
            # Ранее повторная выдача опроса могла менять только версию в БД.
            # Для уже доставленной карточки сверяем с исходным подписанным v1.
            if version > 1 and data.get("plan_version") == 1:
                version = 1
        err = _validate_frozen_plan(
            data, expected_date=self.cycle_date_str(), expected_version=version,
            expected_checksum=row["plan_checksum"],
        )
        if err:
            return None, err
        expected = {r["tg_user_id"]: r["items"] for r in data["ready_recipients"]}
        rows = [poll] if poll is not None else self.repo.conn.execute(
            "SELECT tg_user_id, items_json FROM yougile_polls WHERE cycle_date=? AND version=?",
            (row["cycle_date"], version),
        )
        for stored in rows:
            items = expected.pop(stored["tg_user_id"], None)
            try:
                if not items or json.loads(stored["items_json"], object_pairs_hook=_no_duplicate_keys) != items:
                    return None, "poll-mismatch"
            except (TypeError, ValueError, RecursionError):
                return None, "bad-poll"
        if poll is None and expected:
            return None, "missing-poll"
        return data, None

    def _poll_is_current(self, poll: Any, cycle: Any) -> bool:
        """После сетевого await старая выборка уже не даёт права на отправку."""
        return poll["cycle_date"] == self.cycle_date_str() and self.repo.conn.execute(
            "SELECT 1 FROM yougile_polls p JOIN yougile_cycles c"
            " ON c.cycle_date=p.cycle_date AND c.plan_version=p.version"
            " WHERE p.cycle_date=? AND p.version=? AND p.tg_user_id=? AND p.items_json=?"
            " AND c.plan_checksum IS ? AND c.plan_json=?",
            (poll["cycle_date"], poll["version"], poll["tg_user_id"], poll["items_json"],
             cycle["plan_checksum"], cycle["plan_json"]),
        ).fetchone() is not None

    def _plan_incomplete(self) -> bool:
        row = self._cycle_row()
        return self._has_frozen_plan(row) and self._read_frozen_plan(row)[0] is None

    def _log_plan_incomplete_blocked(self) -> None:
        flag = f"yougile_plan_incomplete_blocked:{self.cycle_date_str()}"
        with contextlib.suppress(Exception):
            if self.repo.meta_get(flag) != "1":
                self.repo.log("yougile_plan_incomplete_blocked", f"cycle={self.cycle_date_str()}")
                self.repo.meta_set(flag, "1")

    async def _send_polls(self, now: datetime) -> list[int]:
        sent: list[int] = []
        cycle = self._cycle_row()
        plan, _ = self._read_frozen_plan(cycle)
        if plan is None:
            self._log_plan_incomplete_blocked()
            return []
        active_version = plan["plan_version"]
        recipients = {r["tg_user_id"]: r["items"] for r in plan["ready_recipients"]}
        rows = self.repo.conn.execute(
            "SELECT * FROM yougile_polls WHERE cycle_date=? AND version=?"
            " AND state='prepared' ORDER BY tg_user_id",
            (self.cycle_date_str(), active_version),
        ).fetchall()
        for poll in rows:
            now = self._fresh_now(now)
            if now >= self.bounds["deadline"] or not self._poll_is_current(poll, cycle):
                break
            tid = int(poll["tg_user_id"])
            if tid not in recipients:
                continue
            text, kb = self._poll_screen(
                recipients[tid], int(poll["focus_idx"] or 0), {}, active_version
            )
            akey = self._poll_action_key("survey", tid, int(poll["version"]))
            # Дозаполнение ledger для планов, замороженных до G4-13 (shadow/hold):
            # только prepared; терминальные состояния не перезаписываются.
            with self.repo.tx() as c:
                c.execute(
                    "INSERT OR IGNORE INTO yougile_delivery"
                    "(action_key, cycle_date, kind, tg_user_id, state, payload_hash,"
                    " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        akey,
                        self.cycle_date_str(),
                        "survey",
                        tid,
                        "prepared",
                        _sha256_text(poll["items_json"]),
                        _py_iso(now),
                        _py_iso(now),
                    ),
                )
            if not self._may_send(tid):
                self._finish_action(
                    akey,
                    now,
                    state="not_delivered",
                    error="not_admitted_or_no_dm",
                    kind="survey",
                    tg_user_id=tid,
                    from_states=("prepared",),
                )
                continue
            if not self._claim_action(akey, now):
                continue
            now = self._fresh_now(now)
            if now >= self.bounds["deadline"]:
                self._finish_action(akey, now, state="not_delivered", error="deadline_after_claim")
                continue
            if not self._poll_is_current(poll, cycle):
                self._finish_action(akey, now, state="prepared", error="poll_changed")
                break
            try:
                msg = await self.api.send_message(tid, text, reply_markup=kb)
            except asyncio.CancelledError:
                self._finish_action(
                    akey,
                    self._fresh_now(now),
                    state="delivery_unknown",
                    error="cancelled_in_send",
                )
                raise
            except Exception as exc:
                self._retry_or_fail(akey, now, exc, self.bounds["deadline"])
                continue
            self._finish_action(
                akey,
                self._fresh_now(now),
                state="delivered",
                message_id=int(msg["message_id"]),
                kind="survey",
                tg_user_id=tid,
            )
            sent.append(tid)
        return sent

    async def _send_reminders(self, now: datetime, just_sent: set[int]) -> None:
        cycle = self._cycle_row()
        plan, _ = self._read_frozen_plan(cycle)
        if plan is None:
            self._log_plan_incomplete_blocked()
            return
        active_version = plan["plan_version"]
        recipients = {r["tg_user_id"]: r["items"] for r in plan["ready_recipients"]}
        rows = self.repo.conn.execute(
            "SELECT * FROM yougile_polls WHERE cycle_date=? AND version=?"
            " AND state='delivered' ORDER BY tg_user_id",
            (self.cycle_date_str(), active_version),
        ).fetchall()
        for poll in rows:
            now = self._fresh_now(now)
            if now >= self.bounds["deadline"] or not self._poll_is_current(poll, cycle):
                break
            tid = int(poll["tg_user_id"])
            if tid in just_sent or tid not in recipients:
                continue
            items = recipients[tid]
            answers = self._answers_for(tid, int(poll["version"]))
            if all(it["task_uuid"] in answers for it in items):
                continue  # полностью ответившим не напоминаем
            if not self._may_send(tid):
                continue  # потерял допуск — новых сообщений не шлём
            akey = self._poll_action_key("reminder", tid, int(poll["version"]))
            with self.repo.tx() as c:
                c.execute(
                    "INSERT OR IGNORE INTO yougile_delivery"
                    "(action_key, cycle_date, kind, tg_user_id, state, payload_hash,"
                    " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        akey,
                        self.cycle_date_str(),
                        "reminder",
                        tid,
                        "prepared",
                        _sha256_text(poll["items_json"]),
                        _py_iso(now),
                        _py_iso(now),
                    ),
                )
            if not self._claim_action(akey, now):
                continue
            now = self._fresh_now(now)
            if now >= self.bounds["deadline"]:
                self._finish_action(akey, now, state="not_delivered", error="deadline_after_claim")
                continue
            pending = len([it for it in items if it["task_uuid"] not in answers])
            text = (
                "Напоминание: опрос по поручениям к собранию ещё не завершён.\n"
                f"Осталось отметить: {pending} из {len(items)}."
            )
            now = self._fresh_now(now)
            if now >= self.bounds["deadline"]:
                self._finish_action(akey, now, state="not_delivered", error="deadline_before_send")
                continue
            if not self._poll_is_current(poll, cycle):
                self._finish_action(akey, now, state="prepared", error="poll_changed")
                break
            try:
                msg = await self.api.send_message(tid, text)
            except asyncio.CancelledError:
                self._finish_action(
                    akey,
                    self._fresh_now(now),
                    state="delivery_unknown",
                    error="cancelled_in_send",
                )
                raise
            except Exception as exc:
                self._retry_or_fail(akey, now, exc, self.bounds["deadline"])
                continue
            self._finish_action(akey, now, state="delivered", message_id=int(msg["message_id"]))

    # ==== входящие ответы ====
    def is_own_callback(self, data: str) -> bool:
        return isinstance(data, str) and data.startswith("yg:")

    def _parse_cb(self, data: str) -> tuple[str, int, int, str | None] | None:
        parts = data.split(":")
        if len(parts) < 4 or parts[0] != "yg":
            return None
        kind = parts[1]
        if parts[2] != self._cycle_tag():
            return None
        try:
            if kind == "s":
                if len(parts) != 6:
                    return None
                idx = int(parts[3])
                ver = int(parts[4])
                code = parts[5]
                if code not in CB_STATUS:
                    return None
                return ("s", idx, ver, code)
            if kind == "n":
                if len(parts) != 5:
                    return None
                return ("n", int(parts[3]), int(parts[4]), None)
            if kind == "c":
                if len(parts) != 5:
                    return None
                return ("c", int(parts[3]), int(parts[4]), None)
        except ValueError:
            return None
        return None

    async def handle_callback(
        self,
        cq_id: str | None,
        user_id: int | None,
        chat_id: int | None,
        message_id: int | None,
        data: str,
        now: datetime | None = None,
        update_id: int | None = None,
    ) -> None:
        now = now or self.clock.now()
        self.sync_cycle(self._fresh_now(now))
        if not self.b_enabled:
            return
        parsed = self._parse_cb(data)
        if parsed is None:
            await self._answer(cq_id, "Неизвестная кнопка")
            return
        if self.mode in ("legacy", "shadow"):
            await self._answer(cq_id, "Кнопка недоступна")
            return
        if user_id is None or chat_id != user_id:
            await self._answer(cq_id, "Нет доступа")
            return
        kind, idx, ver, code = parsed
        cycle_row = self._cycle_row()
        if cycle_row is None or int(cycle_row["plan_version"] or 0) != int(ver):
            await self._answer(cq_id, "Опрос устарел")
            return
        poll = self._participating_poll(user_id, now, callback_update_id=update_id)
        if poll is None or poll["version"] != ver or poll["state"] != "delivered":
            await self._answer(cq_id, "Опрос не найден")
            return
        if message_id is None or poll["message_id"] != message_id:
            await self._answer(cq_id, "Сообщение устарело")
            return
        if not self._may_send(int(user_id)):
            await self._answer(cq_id, "Нет доступа")
            return
        items = json.loads(poll["items_json"])
        if idx < 0 or idx >= len(items):
            await self._answer(cq_id, "Неизвестная кнопка")
            return
        if kind == "n":
            if not now < self.bounds["deadline"]:
                await self._answer(cq_id, "Срок ответа истёк")
                return
            if self._ctx_stale(poll["comment_context_update_id"], update_id):
                same = poll["comment_context_update_id"] == update_id
                await self._answer(cq_id, None if same else "Устарело")
                # После отмены edit фокус уже записан. Повтор не меняет его,
                # а только доводит экран до текущего состояния из БД.
                if poll["refresh_pending"]:
                    await self._refresh_poll_screen(user_id, ver, idx, now, message_id, update_id)
                return
            # снимаем ожидание комментария ДО внешнего edit: отмена/таймаут
            # не оставляют опасный старый фокус
            self.reset_focus(int(user_id), ver, update_id=update_id, focus_idx=idx)
            await self._answer(cq_id, None)
            await self._refresh_poll_screen(
                int(user_id), ver, idx, now, message_id, update_id=update_id
            )
            return
        if kind == "c":
            if not now < self.bounds["deadline"]:
                await self._answer(cq_id, "Срок ответа истёк")
                return
            task_uuid = items[idx]["task_uuid"]
            ans_row = self.repo.conn.execute(
                "SELECT 1 FROM yougile_answers WHERE cycle_date=? AND plan_version=?"
                " AND task_uuid=? AND tg_user_id=?",
                (self.cycle_date_str(), ver, task_uuid, user_id),
            ).fetchone()
            if ans_row is None:
                await self._answer(cq_id, "Сначала отметьте состояние поручения кнопкой")
                return
            stale = False
            with self.repo.tx() as c:
                p2 = c.execute(
                    "SELECT comment_context_update_id FROM yougile_polls"
                    " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                    (self.cycle_date_str(), int(user_id), ver),
                ).fetchone()
                cur_ctx = p2["comment_context_update_id"] if p2 else None
                if self._ctx_stale(cur_ctx, update_id):
                    stale = True
                else:
                    c.execute(
                        "UPDATE yougile_polls SET focus_idx=?, comment_focus=?,"
                        " comment_context_update_id=?, updated_at=?"
                        " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                        (
                            idx,
                            idx,
                            self._ctx_next(cur_ctx, update_id),
                            _py_iso(now),
                            self.cycle_date_str(),
                            int(user_id),
                            ver,
                        ),
                    )
            if stale:
                await self._answer(cq_id, "Устарело")
                return
            await self._answer(cq_id, "Пришлите комментарий одним сообщением к этому поручению.")
            return
        # kind == "s": ответ разрешён строго до дедлайна
        if not now < self.bounds["deadline"]:
            await self._answer(cq_id, "Срок ответа истёк")
            return
        status = CB_STATUS[code]
        task_uuid = items[idx]["task_uuid"]
        outcome = ""
        with self.repo.tx() as c:
            existing = c.execute(
                "SELECT status, status_update_id, comment_update_id, source_update_id,"
                " status_updated_at, updated_at, answered_at FROM yougile_answers"
                " WHERE cycle_date=? AND plan_version=? AND task_uuid=? AND tg_user_id=?",
                (self.cycle_date_str(), ver, task_uuid, user_id),
            ).fetchone()
            if self._event_stale(update_id, existing, "status_update_id", now):
                outcome = "stale"
            else:
                p2 = c.execute(
                    "SELECT comment_context_update_id FROM yougile_polls"
                    " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                    (self.cycle_date_str(), int(user_id), ver),
                ).fetchone()
                cur_ctx = p2["comment_context_update_id"] if p2 else None
                new_ctx = self._ctx_next(cur_ctx, update_id)
                ctx_old = self._ctx_stale(cur_ctx, update_id)
                if existing is not None and existing["status"] == status:
                    if update_id is not None:
                        c.execute(
                            "UPDATE yougile_answers SET status_update_id=?, updated_at=?,"
                            " status_updated_at=?, source_update_id=NULL"
                            " WHERE cycle_date=? AND plan_version=? AND task_uuid=?"
                            " AND tg_user_id=?",
                            (
                                int(update_id),
                                _py_iso(now),
                                _py_iso(now),
                                self.cycle_date_str(),
                                ver,
                                task_uuid,
                                int(user_id),
                            ),
                        )
                    if not ctx_old:
                        c.execute(
                            "UPDATE yougile_polls SET focus_idx=?, comment_focus=NULL,"
                            " comment_context_update_id=?, updated_at=?"
                            " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                            (
                                idx,
                                new_ctx,
                                _py_iso(now),
                                self.cycle_date_str(),
                                int(user_id),
                                ver,
                            ),
                        )
                    outcome = "same_old_ctx" if ctx_old else "same"
                else:
                    c.execute(
                        "INSERT INTO yougile_answers(cycle_date, plan_version, task_uuid,"
                        " tg_user_id, status, answered_at, updated_at, status_update_id,"
                        " status_updated_at) VALUES(?,?,?,?,?,?,?,?,?)"
                        " ON CONFLICT(cycle_date, plan_version, task_uuid, tg_user_id)"
                        " DO UPDATE SET status=excluded.status,"
                        " updated_at=excluded.updated_at,"
                        " status_update_id=COALESCE(excluded.status_update_id,"
                        " yougile_answers.status_update_id),"
                        " status_updated_at=excluded.status_updated_at,"
                        " source_update_id=NULL",
                        (
                            self.cycle_date_str(),
                            ver,
                            task_uuid,
                            int(user_id),
                            status,
                            _py_iso(now),
                            _py_iso(now),
                            int(update_id) if update_id is not None else None,
                            _py_iso(now),
                        ),
                    )
                    if not ctx_old:
                        c.execute(
                            "UPDATE yougile_polls SET focus_idx=?, comment_focus=NULL,"
                            " comment_context_update_id=?, updated_at=?"
                            " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                            (
                                idx,
                                new_ctx,
                                _py_iso(now),
                                self.cycle_date_str(),
                                int(user_id),
                                ver,
                            ),
                        )
                    outcome = "applied_old_ctx" if ctx_old else "applied"
        if outcome == "stale":
            await self._answer(cq_id, "Устарело")
            return  # поздний повтор не перетирает более новый ответ
        if outcome in ("same", "same_old_ctx"):
            await self._answer(cq_id, "Уже отмечено")
            if outcome == "same" and not self._ctx_superseded(int(user_id), ver, update_id):
                ok = await self._refresh_poll_screen(
                    int(user_id), ver, idx, now, message_id, update_id=update_id
                )
                if not ok and not self._ctx_superseded(int(user_id), ver, update_id):
                    self.reset_focus(int(user_id), ver)
            return
        self.repo.log(
            "yougile_answer",
            f"cycle={self.cycle_date_str()} task_index={idx} status={status}",
        )
        await self._answer(cq_id, STATUS_LABELS[status])
        if outcome == "applied" and not self._ctx_superseded(int(user_id), ver, update_id):
            ok = await self._refresh_poll_screen(
                int(user_id), ver, idx, now, message_id, update_id=update_id
            )
            if not ok and not self._ctx_superseded(int(user_id), ver, update_id):
                self.reset_focus(int(user_id), ver)

    def _ctx_superseded(self, user_id: int, ver: int, update_id: int | None) -> bool:
        if update_id is None:
            return False
        row = self.repo.conn.execute(
            "SELECT comment_context_update_id FROM yougile_polls"
            " WHERE cycle_date=? AND tg_user_id=? AND version=?",
            (self.cycle_date_str(), user_id, ver),
        ).fetchone()
        if row is None or row["comment_context_update_id"] is None:
            return False
        return int(row["comment_context_update_id"]) > int(update_id)

    @staticmethod
    def _ctx_next(current: int | None, update_id: int | None) -> int | None:
        if update_id is None:
            return current
        return int(update_id) if current is None else max(int(current), int(update_id))

    @staticmethod
    def _ctx_stale(current: int | None, update_id: int | None) -> bool:
        return update_id is not None and current is not None and int(update_id) <= int(current)

    @staticmethod
    def _event_stale(update_id: int | None, existing: Any, column: str, now: datetime) -> bool:
        if update_id is None or existing is None:
            return False
        keys = existing.keys() if hasattr(existing, "keys") else ()
        val = existing[column] if column in keys else None
        if val is not None:
            return int(update_id) <= int(val)
        # статус старой схемы без ID: сравниваем со временем ответа (строго
        # раньше — равные метки разрешают более новый ID); комментарий без ID
        # по времени статуса не отсекаем (его порядок независим)
        if column == "status_update_id":
            ts = existing["status_updated_at"] if "status_updated_at" in keys else None
            if ts is None:
                ts = existing["updated_at"] if "updated_at" in keys else None
            if ts is None and "answered_at" in keys:
                ts = existing["answered_at"]
            if ts:
                with contextlib.suppress(ValueError):
                    return now <= datetime.fromisoformat(str(ts))
        return False

    def _ui_lock(self, user_id: int, ver: int) -> asyncio.Lock:
        key = (int(user_id), int(ver))
        lock = self._ui_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._ui_locks[key] = lock
        return lock

    def _force_clear_comment_focus(
        self, user_id: int, ver: int, now: datetime,
        expected_context: int | None = None, *, exact: bool = False,
    ) -> None:
        """H03: снять контекст комментария, только если он не ушёл вперёд."""
        sql = (
            "UPDATE yougile_polls SET comment_focus=NULL, updated_at=?"
            " WHERE cycle_date=? AND tg_user_id=? AND version=?"
            " AND comment_focus IS NOT NULL"
        )
        args: list[Any] = [_py_iso(now), self.cycle_date_str(), int(user_id), int(ver)]
        if exact:
            sql += " AND comment_context_update_id IS ?"
            args.append(expected_context)
        with self.repo.tx() as c:
            c.execute(sql, args)

    def _clear_if_context_unchanged(
        self, user_id: int, ver: int, now: datetime, ctx: Any
    ) -> None:
        """Снять фокус только если более новый контекст не появился во время await."""
        self._force_clear_comment_focus(user_id, ver, now, ctx, exact=True)

    async def _ui_abort(
        self, user_id: int, ver: int, idx: int, now: datetime,
        message_id: int | None, update_id: int | None, reason: str,
        expected_context: int | None = None,
    ) -> bool:
        """Снять скрытый контекст (если он всё ещё тот же), сохранив введённый
        текст в очереди, и честно предложить явное повторное открытие."""
        self._clear_if_context_unchanged(user_id, ver, now, expected_context)
        log.info("yougile poll ui abort: %s", reason)
        with contextlib.suppress(Exception):
            await self.api.send_message(
                user_id,
                "Не удалось обновить экран опроса. Введённый текст сохранён; "
                "откройте опрос заново командой /start.",
            )
        return False

    async def _refresh_poll_screen(
        self,
        user_id: int,
        ver: int,
        idx: int,
        now: datetime,
        message_id: int | None,
        update_id: int | None = None,
    ) -> bool:
        """H03: оптимистичный refresh с проверяемой сходимостью UI/фокуса.

        Сериализуем запись одним циклом сверки: после каждого сетевого await
        перечитываем состояние. Если фокус/контекст ушёл вперёд (B→C) или
        предыдущий edit упал на устаревшем экране, повторяем edit для
        актуального состояния. Если сходимость не достигнута либо edit не
        удался при неизменном состоянии — снимаем контекст комментария и явно
        просим открыть опрос заново; сбой не подавляется как успех.
        """
        lock = self._ui_lock(user_id, ver)
        if lock.locked():
            # Новый фокус уже записан. Текущий редактор увидит его после
            # await, второй параллельный edit того же сообщения не нужен.
            return True
        try:
            return await self._edit_poll_screen(lock, user_id, ver, idx, now, message_id, update_id)
        except asyncio.CancelledError:
            # Более новый запрос мог передать свою перерисовку владельцу
            # блокировки и уже завершиться. Не теряем его при отмене владельца.
            if self._ctx_superseded(user_id, ver, update_id):
                await self._edit_poll_screen(lock, user_id, ver, idx, now, message_id, update_id)
            raise

    async def _edit_poll_screen(
        self, lock: asyncio.Lock, user_id: int, ver: int, idx: int, now: datetime,
        message_id: int | None, update_id: int | None,
    ) -> bool:
        async with lock:
            for _attempt in range(4):
                poll = self.repo.conn.execute(
                    "SELECT * FROM yougile_polls WHERE cycle_date=? AND tg_user_id=?"
                    " AND version=?",
                    (self.cycle_date_str(), user_id, ver),
                ).fetchone()
                if poll is None or poll["state"] not in ("delivered", "delivery_unknown"):
                    return False
                if self._read_frozen_plan(self._cycle_row(), poll=poll)[0] is None:
                    return False
                mid = poll["message_id"] or message_id
                if not mid:
                    return False
                ctx = poll["comment_context_update_id"]
                generation = (poll["focus_idx"], poll["comment_focus"], ctx)
                text, kb = self._poll_screen(
                    json.loads(poll["items_json"]), int(poll["focus_idx"]),
                    self._answers_for(user_id, ver), ver,
                )
                failed = False
                try:
                    await self.api.edit_message_text(user_id, int(mid), text, reply_markup=kb)
                except asyncio.CancelledError:
                    self._clear_if_context_unchanged(user_id, ver, now, ctx)
                    raise
                except Exception as exc:  # noqa: BLE001
                    failed = "not modified" not in str(exc).lower()
                    if failed:
                        log.info("yougile poll edit failed: %s", type(exc).__name__)
                # Проверяем результат каждой попытки, включая последнюю.
                current = self.repo.conn.execute(
                    "SELECT focus_idx, comment_focus, comment_context_update_id"
                    " FROM yougile_polls WHERE cycle_date=? AND tg_user_id=? AND version=?",
                    (self.cycle_date_str(), user_id, ver),
                ).fetchone()
                if current is None:
                    return False
                if tuple(current) != generation:
                    continue
                if not failed:
                    if poll["refresh_pending"]:
                        with self.repo.tx() as c:
                            c.execute(
                                "UPDATE yougile_polls SET refresh_pending=0"
                                " WHERE cycle_date=? AND tg_user_id=? AND version=?"
                                " AND focus_idx=? AND comment_focus IS ?"
                                " AND comment_context_update_id IS ?",
                                (poll["cycle_date"], user_id, ver, *generation),
                            )
                    return True
                reason = "edit-failed"
                break
            else:
                reason = "ui-not-converged"
        # Во время отправки уведомления об ошибке возможен новый refresh.
        return await self._ui_abort(
            user_id, ver, idx, now, message_id, update_id,
            reason, current["comment_context_update_id"],
        )

    async def _answer(self, cq_id: str | None, text: str | None) -> None:
        if not cq_id:
            return
        try:
            await self.api.answer_callback_query(cq_id, text)
        except Exception as exc:  # noqa: BLE001
            log.info("yougile callback answer failed: %s", type(exc).__name__)

    def reset_focus(
        self, user_id: int, ver: int | None = None, update_id: int | None = None,
        *, focus_idx: int | None = None, event_at: datetime | None = None,
    ) -> None:
        """Снять ожидание комментария (команда /start, смена контекста, сбой edit)."""
        if not self.b_enabled:
            return
        if ver is None:
            self.sync_cycle()
            if event_at is not None:
                poll = self._participating_poll(user_id, event_at)
                if poll is None:
                    return
                ver = poll["version"]
            else:
                ver = self._active_plan_version()
        with self.repo.tx() as c:
            row = c.execute(
                "SELECT comment_context_update_id FROM yougile_polls"
                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                (self.cycle_date_str(), int(user_id), int(ver)),
            ).fetchone()
            if row is None:
                return
            cur_ctx = row["comment_context_update_id"]
            if self._ctx_stale(cur_ctx, update_id):
                return
            c.execute(
                "UPDATE yougile_polls SET comment_focus=NULL, focus_idx=COALESCE(?,focus_idx),"
                " refresh_pending=CASE WHEN ? IS NULL THEN refresh_pending ELSE 1 END,"
                " comment_context_update_id=?, updated_at=?"
                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                (
                    focus_idx, focus_idx, self._ctx_next(cur_ctx, update_id),
                    _py_iso(self.clock.now()),
                    self.cycle_date_str(),
                    int(user_id),
                    int(ver),
                ),
            )

    def _participating_poll(
        self, user_id: int, received: datetime | None = None, *, callback_update_id: int | None = None
    ) -> Any:
        """Опрос активной версии, который мог быть доставлен к моменту события."""
        if not self.b_enabled:
            return None
        poll = self.repo.conn.execute(
            "SELECT p.* FROM yougile_polls p JOIN yougile_cycles c"
            " ON c.cycle_date=p.cycle_date AND c.plan_version=p.version"
            " WHERE p.cycle_date=? AND p.tg_user_id=?"
            " AND p.state IN ('delivered','delivery_unknown')",
            (self.cycle_date_str(), user_id),
        ).fetchone()
        if poll is None or self._read_frozen_plan(self._cycle_row(), poll=poll)[0] is None:
            return None
        if received is None:
            return poll
        try:
            start = parse_iso(poll["delivered_at"])
            attempt = parse_iso(poll["send_started_at"])
            if poll["state"] == "delivery_unknown":
                start = attempt or start
            elif (start and attempt and attempt <= received < start
                  and _is_plain_int(callback_update_id)):
                # До ответа sendMessage доказательством служит уже принятый
                # callback именно этой карточки. Текст такой связи не имеет.
                queued = self.repo.get_update_row(callback_update_id)
                if queued and parse_iso(queued["received_at"]) == received:
                    obj = json.loads(queued["payload"])
                    cq = obj.get("callback_query") if isinstance(obj, dict) else None
                    if self._callback_matches_poll(cq, poll):
                        start = attempt
        except (TypeError, ValueError, RecursionError):
            return None
        return poll if start is not None and start <= received else None

    def _callback_matches_poll(self, cq: Any, poll: Any) -> bool:
        if not isinstance(cq, dict):
            return False
        parsed = self._parse_cb(str(cq.get("data") or ""))
        sender, msg = cq.get("from"), cq.get("message")
        if not parsed or not isinstance(sender, dict) or not isinstance(msg, dict):
            return False
        chat = msg.get("chat")
        return (
            sender.get("id") == poll["tg_user_id"] and not sender.get("is_bot")
            and isinstance(chat, dict) and chat.get("type") == "private"
            and chat.get("id") == poll["tg_user_id"]
            and _is_plain_int(msg.get("message_id"))
            and (poll["state"] == "sending" or msg["message_id"] == poll["message_id"])
            and parsed[2] == poll["version"]
            and 0 <= parsed[1] < len(json.loads(poll["items_json"]))
        )

    def awaiting_poll_delivery(self, update: dict, received: datetime) -> bool:
        """Отложить раннее нажатие до получения message_id от sendMessage."""
        cq = update.get("callback_query")
        if not self.b_enabled or not isinstance(cq, dict):
            return False
        sender = cq.get("from")
        if not isinstance(sender, dict) or not _is_plain_int(sender.get("id")):
            return False
        if not self.bounds["survey"] <= received < self.bounds["deadline"]:
            return False
        poll = self.repo.conn.execute(
            "SELECT p.* FROM yougile_polls p JOIN yougile_cycles c"
            " ON c.cycle_date=p.cycle_date AND c.plan_version=p.version"
            " WHERE p.cycle_date=? AND p.tg_user_id=? AND p.state='sending'"
            " AND p.send_started_at IS NOT NULL",
            (self.cycle_date_str(), sender["id"]),
        ).fetchone()
        return bool(
            poll and parse_iso(poll["send_started_at"]) <= received
            and self._read_frozen_plan(self._cycle_row(), poll=poll)[0] is not None
            and self._callback_matches_poll(cq, poll)
        )

    def is_poll_participant(self, user_id: int) -> bool:
        """True, если есть доставленный опрос активной версии текущего цикла."""
        self.sync_cycle()
        return self._participating_poll(user_id) is not None

    def is_timely_poll_update(self, update: Any, received_at: Any) -> bool:
        """Одинаковая проверка для retry и сводки. Чтение очереди не меняет цикл."""
        if not isinstance(update, dict) or not isinstance(received_at, str):
            return False
        try:
            received = parse_iso(received_at)
        except ValueError:
            return False
        if received is None or not self.bounds["survey"] <= received < self.bounds["deadline"]:
            return False
        cq = update.get("callback_query")
        if isinstance(cq, dict):
            sender = cq.get("from")
            if not isinstance(sender, dict) or not _is_plain_int(sender.get("id")):
                return False
            poll = self._participating_poll(
                sender["id"], received, callback_update_id=update.get("update_id")
            )
            return (
                poll is not None and poll["state"] == "delivered"
                and self._callback_matches_poll(cq, poll) and self._may_send(sender["id"])
            )
        msg = update.get("message")
        if not isinstance(msg, dict):
            return False
        text = msg.get("text")
        if not isinstance(text, str) or not text.strip() or text.lstrip().startswith("/"):
            return False
        sender = msg.get("from")
        uid = sender.get("id") if isinstance(sender, dict) else None
        chat = msg.get("chat")
        if not _is_plain_int(uid) or not isinstance(chat, dict) or chat.get("type") != "private":
            return False
        if chat.get("id") != uid:
            return False
        if sender.get("is_bot") or not self._may_send(uid):
            return False
        return self._participating_poll(uid, received) is not None

    def _has_pending_timely_poll_update(self) -> bool:
        """Pending-событие, которое обязано попасть в сводку до заморозки."""
        rows = self.repo.conn.execute(
            "SELECT payload, received_at FROM update_queue WHERE status='pending'"
        )
        for prow in rows:
            try:
                obj = json.loads(prow["payload"])
            except (TypeError, ValueError):
                continue
            if self.is_timely_poll_update(obj, prow["received_at"]):
                return True
            if isinstance(obj, dict) and obj.get("callback_query"):
                with contextlib.suppress(ValueError, TypeError):
                    if self.awaiting_poll_delivery(obj, parse_iso(prow["received_at"])):
                        return True
        return False

    async def handle_text(
        self,
        user_id: int | None,
        chat_id: int | None,
        text: str,
        now: datetime | None = None,
        update_id: int | None = None,
    ) -> bool:
        """Комментарий по явному нажатию «✏️ Комментарий». True — перехвачено."""
        now = now or self.clock.now()
        if user_id is None or chat_id != user_id or not text.strip() or text.lstrip().startswith("/"):
            return False
        if update_id is not None:
            # Принадлежность уже принятого текста переживает смену версии,
            # цикла и последующие правки ответа. Для старых БД проверяем и ответ.
            handled = self.repo.conn.execute(
                "SELECT 1 FROM yougile_text_updates WHERE tg_user_id=? AND update_id=?"
                " UNION ALL SELECT 1 FROM yougile_answers WHERE tg_user_id=?"
                " AND comment_update_id=? AND comment=? LIMIT 1",
                (user_id, update_id, user_id, update_id, text),
            ).fetchone()
            if handled is not None:
                return True
        self.sync_cycle(self._fresh_now(now))
        if self.mode not in ("pilot", "delivery_hold"):
            return False
        if not self.bounds["survey"] <= now < self.bounds["deadline"]:
            return False
        poll = self._participating_poll(user_id, now)
        if poll is None:
            return False
        ver = poll["version"]
        if poll["comment_focus"] is None:
            # текст без открытого комментария всё равно продвигает порядок
            # контекста: позднее восстановление старой кнопки не вооружит его
            if update_id is not None:
                with self.repo.tx() as c:
                    c.execute(
                        "UPDATE yougile_polls SET comment_context_update_id=?,"
                        " comment_focus=NULL"
                        " WHERE cycle_date=? AND tg_user_id=? AND version=?"
                        " AND (comment_context_update_id IS NULL OR comment_context_update_id < ?)",
                        (
                            int(update_id),
                            self.cycle_date_str(),
                            int(user_id),
                            ver,
                            int(update_id),
                        ),
                    )
            return False  # нет явного ожидания комментария — не перехватываем
        if self._ctx_stale(poll["comment_context_update_id"], update_id):
            return False  # восстановленный старый текст не привязывается к новому выбору
        if not self._may_send(int(user_id)):
            self.reset_focus(int(user_id), ver)
            return False
        items = json.loads(poll["items_json"])
        idx = int(poll["comment_focus"])
        if idx < 0 or idx >= len(items):
            self.reset_focus(int(user_id), ver)
            return False
        task_uuid = items[idx]["task_uuid"]
        row = self.repo.conn.execute(
            "SELECT status, comment_update_id, updated_at, answered_at FROM yougile_answers"
            " WHERE cycle_date=? AND plan_version=? AND task_uuid=? AND tg_user_id=?",
            (self.cycle_date_str(), ver, task_uuid, user_id),
        ).fetchone()
        if row is None:
            self.reset_focus(int(user_id), ver)
            if self.mode == "delivery_hold":
                return False  # в hold не удаляем и не шлём подсказку
            with contextlib.suppress(Exception):
                await self.api.send_message(
                    user_id,
                    "Сначала отметьте состояние поручения кнопкой — затем снова "
                    "нажмите «✏️ Комментарий» и пришлите текст.",
                )
            return True
        comment = text  # дословно, без LLM и нормализации
        outcome = ""
        with self.repo.tx() as c:
            p2 = c.execute(
                "SELECT comment_focus, comment_context_update_id FROM yougile_polls"
                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                (self.cycle_date_str(), int(user_id), ver),
            ).fetchone()
            r2 = c.execute(
                "SELECT comment_update_id, updated_at, answered_at FROM yougile_answers"
                " WHERE cycle_date=? AND plan_version=? AND task_uuid=? AND tg_user_id=?",
                (self.cycle_date_str(), ver, task_uuid, int(user_id)),
            ).fetchone()
            cur_ctx = p2["comment_context_update_id"] if p2 else None
            if (
                p2 is None
                or p2["comment_focus"] is None
                or int(p2["comment_focus"]) != idx
                or r2 is None
                or self._ctx_stale(cur_ctx, update_id)
            ):
                outcome = "drop"
                if (
                    p2 is not None
                    and update_id is not None
                    and not self._ctx_stale(cur_ctx, update_id)
                ):
                    # гонка: между SELECT и транзакцией открылся новый комментарий;
                    # этот текст пришёл позже — снимаем ожидание и двигаем контекст
                    c.execute(
                        "UPDATE yougile_polls SET comment_focus=NULL,"
                        " comment_context_update_id=?, updated_at=?"
                        " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                        (
                            self._ctx_next(cur_ctx, update_id),
                            _py_iso(now),
                            self.cycle_date_str(),
                            int(user_id),
                            ver,
                        ),
                    )
            elif self._event_stale(update_id, r2, "comment_update_id", now):
                outcome = "stale"
            else:
                c.execute(
                    "UPDATE yougile_answers SET comment=?, updated_at=?,"
                    " comment_update_id=COALESCE(?, comment_update_id)"
                    " WHERE cycle_date=? AND plan_version=? AND task_uuid=?"
                    " AND tg_user_id=?",
                    (
                        comment,
                        _py_iso(now),
                        int(update_id) if update_id is not None else None,
                        self.cycle_date_str(),
                        ver,
                        task_uuid,
                        int(user_id),
                    ),
                )
                c.execute(
                    "UPDATE yougile_polls SET comment_focus=NULL,"
                    " comment_context_update_id=?, updated_at=?"
                    " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                    (
                        self._ctx_next(cur_ctx, update_id),
                        _py_iso(now),
                        self.cycle_date_str(),
                        int(user_id),
                        ver,
                    ),
                )
                if update_id is not None:
                    c.execute(
                        "INSERT OR IGNORE INTO yougile_text_updates"
                        "(cycle_date, plan_version, tg_user_id, update_id, task_uuid, created_at)"
                        " VALUES(?,?,?,?,?,?)",
                        (self.cycle_date_str(), ver, int(user_id), int(update_id),
                         task_uuid, _py_iso(now)),
                    )
                outcome = "ok"
        if outcome == "drop":
            return False
        if outcome == "stale":
            return True  # поздний повтор не перетирает более новый комментарий
        if self.mode != "delivery_hold":
            with contextlib.suppress(Exception):
                await self.api.send_message(user_id, "Комментарий сохранён к выбранному поручению.")
        return True

    # ==== снимок перед собранием ====
    async def _capture_pre_snapshot(self, now: datetime) -> None:
        row = self._cycle_row()
        if row is None or row["pre_snapshot_json"]:
            return
        try:
            src = self._open_source()
            res = src.list_open_tasks()
            payload = {
                "captured_at": _py_iso(now),
                "captured_msk": _msk_iso(now),
                "complete": bool(res.complete),
                "tasks": [
                    {
                        "task_uuid": t.uuid,
                        "public_id": t.public_id,
                        "title": t.title,
                        "column_id": t.column_id,
                    }
                    for t in res.items
                ],
            }
            text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            _write_private(self._art_dir() / "pre-snapshot.json", text)
            self._update_cycle(now, pre_snapshot_json=text, pre_snapshot_at=_py_iso(now))
        except Exception as exc:  # noqa: BLE001
            log.info("yougile pre-snapshot unavailable: %s", type(exc).__name__)

    # ==== сводка ====
    def _delivery_states(self, version: int | None = None) -> dict[int, str]:
        """H05: состояния доставки ТОЛЬКО активной версии плана."""
        ver = self._active_plan_version() if version is None else int(version)
        if ver <= 0:
            ver = 1
        # Интерфейс активной версии — по строкам опросов этой версии...
        out: dict[int, str] = {}
        for r in self.repo.conn.execute(
            "SELECT tg_user_id, state FROM yougile_polls"
            " WHERE cycle_date=? AND version=?",
            (self.cycle_date_str(), ver),
        ).fetchall():
            out[int(r["tg_user_id"])] = str(r["state"])
        # ...а ledger — только с ключом активной версии (v1 ledger не влияет)
        rows = self.repo.conn.execute(
            "SELECT tg_user_id, state, action_key FROM yougile_delivery"
            " WHERE cycle_date=? AND kind='survey' AND action_key NOT IN"
            " (SELECT claimed_key FROM yougile_delivery WHERE claimed_key IS NOT NULL)",
            (self.cycle_date_str(),),
        ).fetchall()
        for r in rows:
            if _poll_version_from_action_key(str(r["action_key"])) != ver:
                continue
            out[int(r["tg_user_id"])] = r["state"]
        return out

    def _build_summary(self, now: datetime, plan_payload: dict) -> dict:
        """Замороженный снимок сводки по нормативным статусам Q6."""
        from .surveys.models import AnswerState, SurveySummary

        deliveries = self._delivery_states()
        # План уже сопоставлен с опросами. Не перечитываем изменяемые копии.
        allowed_pairs = {
            (rec["tg_user_id"], item["task_uuid"])
            for rec in plan_payload["ready_recipients"] for item in rec["items"]
        }
        ver = int(plan_payload.get("plan_version") or 1)
        answers_rows = self.repo.conn.execute(
            "SELECT * FROM yougile_answers WHERE cycle_date=? AND plan_version=?",
            (self.cycle_date_str(), ver),
        ).fetchall()
        answers = {(int(r["tg_user_id"]), r["task_uuid"]): r for r in answers_rows}
        rows: list[dict] = []
        recipients: dict[int, dict] = {}
        seen_recipients: set[int] = set()
        tasks_public = []
        seen_tasks: set[str] = set()
        no_address_seen: set[str] = set()
        processed_pairs: set[tuple[int, str]] = set()
        pairs_by_task: dict[str, set[int]] = {}
        for item0 in plan_payload["items"]:
            tuuid0 = str(item0["task_uuid"])
            for a0 in item0["assignments"]:
                if (
                    a0.get("delivery_eligible")
                    and a0.get("tg_user_id") is not None
                    and (int(a0["tg_user_id"]), tuuid0) in allowed_pairs
                ):
                    pairs_by_task.setdefault(tuuid0, set()).add(int(a0["tg_user_id"]))
        no_address = 0
        for item in plan_payload["items"]:
            tuuid = str(item["task_uuid"])
            eligible = [
                a
                for a in item["assignments"]
                if a["delivery_eligible"]
                and a.get("tg_user_id") is not None
                and (int(a["tg_user_id"]), tuuid) in allowed_pairs
            ]
            pid = item.get("public_id") or tuuid
            if tuuid not in seen_tasks:
                seen_tasks.add(tuuid)
                tasks_public.append(pid)
            if not eligible:
                if tuuid in pairs_by_task:
                    continue  # у задачи есть разрешённая пара в другом дубле
                if tuuid in no_address_seen:
                    continue
                no_address_seen.add(tuuid)
                no_address += 1
                rows.append(
                    {
                        "task_uuid": item["task_uuid"],
                        "public_id": item.get("public_id"),
                        "title": item["title"],
                        "assignee": "не определён (опрос не отправлялся)",
                        "person_key": None,
                        "delivery": "prepared",
                        "state": None,
                        "status_code": "not_polled",
                        "comment": None,
                        "status_label": None,
                        "url": item.get("url"),
                    }
                )
                continue
            for a in eligible:
                tid = int(a["tg_user_id"])
                if (tid, tuuid) in processed_pairs:
                    continue  # одна разрешённая пара не потребляется дважды
                processed_pairs.add((tid, tuuid))
                seen_recipients.add(tid)
                delivery = deliveries.get(tid, "prepared")
                ans = answers.get((tid, item["task_uuid"]))
                if delivery == "delivery_unknown":
                    row_state = None
                    status_code = "delivery_unknown"
                elif delivery == "not_delivered":
                    row_state = None
                    status_code = "not_delivered"
                elif delivery != "delivered":
                    row_state = None
                    status_code = "not_polled"
                elif ans is None:
                    row_state = AnswerState.NO_RESPONSE.value
                    status_code = "no_response"
                elif ans["status"] == "done":
                    row_state = AnswerState.ANSWERED.value
                    status_code = "answered"
                else:
                    row_state = AnswerState.PARTIALLY_ANSWERED.value
                    status_code = "partially_answered"
                # имя получателя только для текста сводки; в логах не используется
                name = (
                    next(
                        (
                            p.get("member_display_name")
                            for p in item["assignees"]
                            if p.get("member_tg_id") == tid
                        ),
                        None,
                    )
                    or f"участник {len(seen_recipients)}"
                )
                row = {
                    "task_uuid": item["task_uuid"],
                    "public_id": item.get("public_id"),
                    "title": item["title"],
                    "assignee": name,
                    "person_key": f"tg:{tid}",
                    "delivery": delivery
                    if delivery in ("delivered", "not_delivered", "delivery_unknown")
                    else "prepared",
                    "state": row_state,
                    "status_code": status_code,
                    "comment": (ans["comment"] if ans else None),
                    "status_label": (
                        STATUS_LABELS.get(ans["status"], ans["status"]) if ans else None
                    ),
                    "url": item.get("url"),
                }
                rows.append(row)
                rec = recipients.setdefault(
                    int(tid),
                    {
                        "name": name,
                        "delivery": delivery,
                        "answered": 0,
                        "total": 0,
                        "partial": 0,
                    },
                )
                rec["total"] += 1
                if ans is not None:
                    if ans["status"] == "done":
                        rec["answered"] += 1
                    else:
                        rec["partial"] += 1
        # агрегат по получателю (частичный ответ отдельно от полного)
        for rec in recipients.values():
            if rec["delivery"] == "delivery_unknown":
                rec["status"] = "delivery_unknown"
            elif rec["delivery"] == "not_delivered":
                rec["status"] = "not_delivered"
            elif rec["delivery"] != "delivered":
                rec["status"] = "not_polled"
            elif rec["answered"] + rec["partial"] == 0:
                rec["status"] = "no_response"
            elif rec["answered"] == rec["total"]:
                rec["status"] = "answered"
            else:
                rec["status"] = "partially_answered"
        # используем существующую модель/рендерер там, где семантика совпадает
        summary = SurveySummary(
            cycle_id=f"c-{self.cycle_date_str()}",
            meeting_date=self.cycle_date_str(),
        )
        for r in rows:
            summary.rows.append(r)
        summary.answered = list(
            dict.fromkeys(
                r["public_id"] or r["task_uuid"] for r in rows if r["status_code"] == "answered"
            )
        )
        summary.partially = list(
            dict.fromkeys(
                r["public_id"] or r["task_uuid"]
                for r in rows
                if r["status_code"] == "partially_answered"
            )
        )
        summary.no_response = list(
            dict.fromkeys(
                r["public_id"] or r["task_uuid"] for r in rows if r["status_code"] == "no_response"
            )
        )
        summary.not_polled = list(
            dict.fromkeys(
                r["public_id"] or r["task_uuid"]
                for r in rows
                if r["status_code"] in ("not_polled", "not_delivered", "delivery_unknown")
            )
        )
        counters = {
            "tasks": len(tasks_public),
            "assignments": sum(1 for r in rows if r["person_key"] is not None),
            "tasks_without_address": no_address,
            "recipients": len(recipients),
            "recipients_by_status": {
                k: sum(1 for r in recipients.values() if r["status"] == k)
                for k in (
                    "answered",
                    "partially_answered",
                    "no_response",
                    "not_polled",
                    "not_delivered",
                    "delivery_unknown",
                )
            },
            "rows_by_status": {
                k: sum(1 for r in rows if r["status_code"] == k)
                for k in (
                    "answered",
                    "partially_answered",
                    "no_response",
                    "not_polled",
                    "not_delivered",
                    "delivery_unknown",
                )
            },
        }
        return {
            "cycle_date": self.cycle_date_str(),
            "frozen_at": _py_iso(now),
            "frozen_at_msk": _msk_iso(now),
            "plan_checksum": plan_payload.get("checksum"),
            "counters": counters,
            "rows": rows,
            "recipients_private": [
                {"tg_user_id": tid, **{k: v for k, v in rec.items()}}
                for tid, rec in sorted(recipients.items())
            ],
        }

    @staticmethod
    def _render_summary(snapshot: dict) -> str:
        from datetime import date as _date

        cycle = str(snapshot.get("cycle_date") or "")
        try:
            date_human = _date.fromisoformat(cycle).strftime("%d.%m.%Y")
        except ValueError:
            date_human = cycle or "—"
        lines = [
            f"Сводка по поручениям к собранию {date_human}",
            "",
        ]
        c = snapshot["counters"]
        labels = {
            "answered": "ответили полностью",
            "partially_answered": "ответили частично",
            "no_response": "доставлено, без ответа",
            "not_polled": "не опрошены",
            "not_delivered": "не доставлено",
            "delivery_unknown": "исход доставки неизвестен",
        }
        lines.append("Получатели:")
        for key, label in labels.items():
            n = c["recipients_by_status"].get(key, 0)
            if n:
                lines.append(f"— {label}: {n}")
        if not c["recipients"]:
            lines.append("— доставляемых получателей не было")
        lines.append("")
        header_text = "\n".join(lines)

        seen: set[tuple] = set()
        blocks: list[list[str]] = []
        for row in snapshot["rows"]:
            # два разных получателя с одинаковым именем не сливаются
            key = (row["task_uuid"], row.get("person_key") or row.get("assignee"))
            if key in seen:
                continue
            seen.add(key)
            pid = row.get("public_id") or row["task_uuid"]
            title = str(row.get("title") or "")
            if len(title) > 300:
                title = title[:297] + "…"
            block = [f"{pid}: {title}", f"Ответственный: {row['assignee']}"]
            if row["status_code"] == "delivery_unknown":
                block.append("Доставка: исход неизвестен")
            elif row["status_code"] == "not_delivered":
                block.append("Доставка: не доставлено")
            elif row["status_code"] == "not_polled":
                block.append("Доставка: не опрашивался")
            elif row["status_code"] == "no_response":
                block.append("Ответ: нет ответа")
            else:
                block.append(f"Ответ: {row['status_label']}")
            if row.get("comment"):
                comment = str(row["comment"])
                if len(comment) > 800:
                    comment = comment[:797] + "…"
                block.append(f"Комментарий: {comment}")
            block.append("")
            blocks.append(block)

        footer = [
            "Итог: это предварительная сводка по ответам, полученным строго до 21:30 МСК; "
            "часть данных могла не войти из-за ограничений источника."
        ]
        # Telegram sendMessage limit — 4096 символов; держим сводку в одном
        # сообщении, не теряя счётчики и честно помечая сокращение строк.
        limit = 3900
        out = list(lines)
        total = len(header_text)
        shown = 0
        reserve = len("\n".join(footer)) + 120
        for block in blocks:
            block_text = "\n".join(block)
            if total + len(block_text) + 1 > limit - reserve:
                break
            out.extend(block)
            total += len(block_text) + 1
            shown += 1
        remaining = len(blocks) - shown
        if remaining > 0:
            out.append(
                f"… Показаны не все строки: ещё {remaining}. Полный снимок сохранён в summary.json."
            )
            out.append("")
        out.extend(footer)
        text = "\n".join(out).strip() + "\n"
        if len(text) > 4096:
            text = text[:4050] + "\n… (сводка сокращена)\n"
        return text

    def _report_corrupt_plan(self, now: datetime, reason: str) -> None:
        """G09: повреждённый plan_json — безопасный отказ без публикации."""
        flag = f"yougile_summary_plan_corrupt:{self.cycle_date_str()}"
        row = self.repo.conn.execute("SELECT value FROM meta WHERE key=?", (flag,)).fetchone()
        if row is not None and row["value"] == "1":
            return
        with self.repo.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES(?, '1')",
                (flag,),
            )
            c.execute(
                "INSERT INTO event_log(at, kind, detail) VALUES(?,?,?)",
                (
                    _py_iso(now),
                    "yougile_summary_plan_corrupt",
                    f"cycle={self.cycle_date_str()} reason={reason}",
                ),
            )

    async def _freeze_summary(self, now: datetime) -> None:
        row = self._cycle_row()
        if row is None or row["summary_snapshot"]:
            return
        if not self._has_frozen_plan(row):
            return
        plan_payload, error = self._read_frozen_plan(row)
        if plan_payload is None:
            self._report_corrupt_plan(now, error or "not-json")
            return
        # Зависшие sending с мёртвым владельцем классифицируются как unknown.
        self._reconcile_unknown(now, stale_seconds=0)
        # своевременно принятые (received_at < дедлайна) события активной
        # версии по доставленному опросу обрабатываются до заморозки; чужой
        # pending, старая версия и prepared/sending не барьер.
        if self._has_pending_timely_poll_update():
            return
        snapshot = self._build_summary(now, plan_payload)
        text = json.dumps(snapshot, ensure_ascii=False, allow_nan=False)
        _write_private(self._art_dir() / "summary.json", text)
        render = self._render_summary(snapshot)
        _write_private(self._art_dir() / "summary.txt", render)
        with self.repo.tx() as c:
            c.execute(
                "UPDATE yougile_cycles SET summary_snapshot=?, summary_frozen_at=?, updated_at=?"
                " WHERE cycle_date=? AND summary_snapshot IS NULL",
                (text, _py_iso(now), _py_iso(now), self.cycle_date_str()),
            )

    async def _publish_summary(self, now: datetime) -> None:
        row = self._cycle_row()
        if row is None or not row["summary_snapshot"]:
            return
        chat_id = getattr(self.settings, "target_chat_id", None)
        thread_id = getattr(self.settings, "target_thread_id", None)
        if chat_id is None:
            return
        target = f"{chat_id}:{thread_id}"
        akey = action_key("summary", self.pilot_date, target)
        if self.mode != "pilot":
            return
        if self._plan_incomplete():
            self._log_plan_incomplete_blocked()
            return
        now = self._fresh_now(now)
        if now >= self.bounds["summary_until"]:
            # запоздалая сводка после полуночи не публикуется автоматически
            return
        with self.repo.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO yougile_delivery"
                "(action_key, cycle_date, kind, state, payload_hash, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (
                    akey,
                    self.cycle_date_str(),
                    "summary",
                    "prepared",
                    _sha256_text(row["summary_snapshot"]),
                    _py_iso(now),
                    _py_iso(now),
                ),
            )
        if not self._claim_action(akey, now):
            return
        now = self._fresh_now(now)
        if now >= self.bounds["summary_until"]:
            self._finish_action(akey, now, state="not_delivered", error="after_midnight")
            return
        text = self._render_summary(json.loads(row["summary_snapshot"]))
        now = self._fresh_now(now)
        if now >= self.bounds["summary_until"]:
            self._finish_action(akey, now, state="not_delivered", error="after_midnight")
            return
        try:
            msg = await self.api.send_message(int(chat_id), text, message_thread_id=thread_id)
        except asyncio.CancelledError:
            self._finish_action(
                akey, self._fresh_now(now), state="delivery_unknown", error="cancelled_in_send"
            )
            raise
        except Exception as exc:
            self._retry_or_fail(akey, now, exc, self.bounds["summary_until"])
            return
        self._finish_action(akey, now, state="delivered", message_id=int(msg["message_id"]))

    # ==== протокол ====
    async def _build_protocol(self, now: datetime) -> tuple[str, dict, dict] | None:
        """Снимок и протокол из read-only источника. None — ошибка/не найден."""
        from .meeting.models import Completeness
        from .meeting.protocol import BuildInput, MeetingBuilder
        from .meeting.rendering import build_rich_message, render_strict_text
        from .meeting.timeline import find_meeting_page

        src = self._open_source()
        pages_res = src.list_meeting_pages()
        match = find_meeting_page(list(pages_res.items), self.cycle_date_str())
        if match.page is None:
            return None, {"code": match.ambiguity_code or "MEETING_PAGE_NOT_FOUND"}, {}
        page = src.get_meeting_page(match.page.page_uuid)
        board = src.get_board_events(self.config.tasks_board_uuid)
        events = list(board.items)
        tasks: dict[str, Any] = {}
        histories: dict[str, list] = {}
        seen: list[str] = []
        for ev in events:
            if ev.task_uuid and ev.task_uuid not in seen:
                seen.append(ev.task_uuid)
        tasks_failed = 0
        histories_failed = 0
        for uid in seen:
            try:
                tasks[uid] = src.get_task(uid)
            except Exception:  # noqa: BLE001
                tasks_failed += 1
            try:
                hres = src.get_task_history(uid)
                histories[uid] = list(hres.items)
                if not getattr(hres, "complete", True):
                    histories_failed += 1
            except Exception:  # noqa: BLE001
                histories_failed += 1
        # предварительный снимок повестки как доказательство (не agenda_at_start,
        # если время сбора не доказывает состояние до начала собрания)
        snap_payload = {
            "meeting_date": self.cycle_date_str(),
            "captured_at": _py_iso(now),
            "page_uuid": getattr(page, "page_uuid", None),
            "page_title": getattr(page, "title", None),
            "board_complete": bool(board.complete),
            "events": len(events),
            "tasks": len(tasks),
        }
        _write_private(
            self._art_dir() / "protocol-snapshot.json",
            json.dumps(snap_payload, ensure_ascii=False, allow_nan=False),
        )
        builder = MeetingBuilder(self.config)
        out = builder.build(
            BuildInput(
                page=page,
                meeting_date=self.cycle_date_str(),
                board_events=events,
                tasks=tasks,
                task_histories=histories,
                data_origin="real_yougile",
                agenda_at_start={},
                agenda_at_start_complete=False,
                captured_at=None,
                coverage_complete=bool(
                    board.complete and pages_res.complete and not histories_failed
                ),
                source_complete=bool(
                    board.complete
                    and pages_res.complete
                    and not tasks_failed
                    and not histories_failed
                ),
                page_updated_at=getattr(page, "updated_at", None),
                known_page_uuids={
                    str(x.page_uuid)
                    for x in list(pages_res.items) + list(match.candidates)
                    if getattr(x, "page_uuid", None)
                },
            )
        )
        if out.model is None or out.doc is None:
            codes = [e.get("code") for e in out.diagnostics.entries][:10]
            return None, {"code": "PROTOCOL_BUILD_FAILED", "diagnostics": codes}, snap_payload
        if out.completeness is Completeness.FAILED:
            return None, {"code": "RECONSTRUCTION_FAILED"}, snap_payload
        text = render_strict_text(out.doc)
        rb = build_rich_message(out.doc)
        meta = {
            "completeness": out.completeness.value,
            "source_complete": bool(out.model.source_complete),
            "historical_version": out.model.historical_version,
            "blocks": rb.blocks_count,
            "chars": rb.chars,
            "rich_exceeds_limits": rb.exceeds_limits,
            "diagnostics": [e.get("code") for e in out.diagnostics.entries][:20],
        }
        _write_private(self._art_dir() / "protocol.txt", text)
        _write_private(
            self._art_dir() / "protocol.rich.json",
            json.dumps(rb.rich_message, ensure_ascii=False, allow_nan=False),
        )
        _write_private(
            self._art_dir() / "diagnostics.json",
            json.dumps(meta, ensure_ascii=False, allow_nan=False),
        )
        return text, meta, rb.rich_message

    async def _run_protocol(self, now: datetime) -> None:
        now = self._fresh_now(now)
        # синхронизируем состояние цикла из ledger даже после закрытия окна:
        # иначе поздний тик навсегда оставит protocol_state=ready
        self._sync_protocol_state_from_ledger(now)
        if now < self.bounds["protocol"] or now > self.bounds["protocol_retry_until"]:
            return
        row = self._cycle_row()
        if row is None:
            return
        state = row["protocol_state"] or ""
        if state in (
            "delivered",
            "delivery_unknown",
            "rich_rejected",
            "limit_exceeded",
            "not_delivered",
        ):
            return
        # уже есть готовый payload, но отправка не состоялась — пробуем отправить
        if row["protocol_rich_json"] and state in ("ready", "sending"):
            if self.mode == "pilot":
                await self._send_protocol(now)
            return
        meta = {}
        with contextlib.suppress(Exception):
            meta = json.loads(row["protocol_meta"] or "{}")
        attempts = int(meta.get("attempts", 0))
        if attempts >= 6:
            return
        last = meta.get("last_attempt_at")
        if last:
            with contextlib.suppress(Exception):
                if (now - datetime.fromisoformat(last)).total_seconds() < 300:
                    return
        meta["attempts"] = attempts + 1
        meta["last_attempt_at"] = _py_iso(now)
        try:
            text, info, rich = await self._build_protocol(now)
        except Exception as exc:  # noqa: BLE001
            info = {"code": type(exc).__name__}
            text, rich = None, {}
        if text is None:
            meta["last_error"] = info
            self._update_cycle(now, protocol_state="retry", protocol_meta=json.dumps(meta))
            self.repo.log(
                "yougile_protocol_not_ready",
                f"cycle={self.cycle_date_str()} code={info.get('code')}",
            )
            return
        if info.get("rich_exceeds_limits"):
            self._update_cycle(
                now,
                protocol_text=text,
                protocol_rich_json=json.dumps(rich, ensure_ascii=False, allow_nan=False),
                protocol_state="limit_exceeded",
                protocol_meta=json.dumps({**meta, "info": info}),
            )
            return
        if self.mode == "shadow":
            self._update_cycle(
                now,
                protocol_text=text,
                protocol_rich_json=json.dumps(rich, ensure_ascii=False, allow_nan=False),
                protocol_state="shadow_ready",
                protocol_meta=json.dumps({**meta, "info": info}),
            )
            return
        self._update_cycle(
            now,
            protocol_text=text,
            protocol_rich_json=json.dumps(rich, ensure_ascii=False, allow_nan=False),
            protocol_state="ready",
            protocol_meta=json.dumps({**meta, "info": info}),
        )
        if self.mode == "pilot":
            await self._send_protocol(now)

    async def _send_protocol(self, now: datetime) -> None:
        if self.mode != "pilot":
            return  # shadow/hold никогда не публикуют внешний протокол
        row = self._cycle_row()
        if row is None or not row["protocol_rich_json"]:
            return
        now = self._fresh_now(now)
        if now > self.bounds["protocol_retry_until"]:
            return
        chat_id = getattr(self.settings, "target_chat_id", None)
        thread_id = getattr(self.settings, "target_thread_id", None)
        if chat_id is None:
            return
        target = f"{chat_id}:{thread_id}"
        akey = action_key("protocol", self.pilot_date, target)
        with self.repo.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO yougile_delivery"
                "(action_key, cycle_date, kind, state, payload_hash, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (
                    akey,
                    self.cycle_date_str(),
                    "protocol",
                    "prepared",
                    _sha256_text(row["protocol_rich_json"]),
                    _py_iso(now),
                    _py_iso(now),
                ),
            )
        if not self._claim_action(akey, now):
            return
        now = self._fresh_now(now)
        if now > self.bounds["protocol_retry_until"]:
            self._finish_action(akey, now, state="not_delivered", error="protocol_window_closed")
            self._update_cycle(now, protocol_state="not_delivered")
            return
        rich = json.loads(row["protocol_rich_json"])
        now = self._fresh_now(now)
        if now > self.bounds["protocol_retry_until"]:
            self._finish_action(akey, now, state="not_delivered", error="protocol_window_closed")
            self._update_cycle(now, protocol_state="not_delivered")
            return
        try:
            msg = await self.api.send_rich_message(int(chat_id), rich, message_thread_id=thread_id)
        except asyncio.CancelledError:
            self._finish_action(
                akey, self._fresh_now(now), state="delivery_unknown", error="cancelled_in_send"
            )
            raise
        except Exception as exc:
            outcome = self._retry_or_fail(akey, now, exc, self.bounds["protocol_retry_until"])
            if outcome == "retry":
                self._update_cycle(now, protocol_state="ready")
            elif outcome == "delivery_unknown":
                self._update_cycle(now, protocol_state="delivery_unknown")
            else:
                status = int(getattr(exc, "status", 0) or 0)
                state = (
                    "rich_rejected" if 400 <= status < 500 and status != 429 else "not_delivered"
                )
                self._update_cycle(now, protocol_state=state)
            return
        self._finish_action(akey, now, state="delivered", message_id=int(msg["message_id"]))
        self._update_cycle(now, protocol_state="delivered")
        self.repo.log("yougile_protocol_delivered", f"cycle={self.cycle_date_str()}")

    # ==== главный тик ====
    async def tick(self, now: datetime | None = None) -> None:
        now = now or self.clock.now()
        if self.mode == "legacy":
            return
        self.sync_cycle(now)
        if not self.in_window(now):
            local = now.astimezone(MSK)
            if local > self.bounds["protocol_retry_until"]:
                # G14: закрытое окно протокола всё равно сверяем с ledger
                # (смена часов после claim или ручной not_delivered в журнале).
                self._reconcile_unknown(now, stale_seconds=120)
                self._sync_protocol_state_from_ledger(now)
            return
        # Параллельный/повторный тик не должен обрывать свежую отправку:
        # только строки старше 120 секунд считаются упавшим процессом.
        self._reconcile_unknown(now, stale_seconds=0)
        self._ensure_cycle(now)
        # 1. план замораживается один раз в пределах вторника до дедлайна
        if self.b_enabled and self.bounds["survey"] <= now < self.bounds["deadline"]:
            await self._freeze_plan(now)
        # 2. отправки/напоминания/сводка (только контур B)
        if self.mode == "delivery_hold":
            return
        if self.b_enabled and self.mode == "pilot":
            just_sent: set[int] = set()
            if self.bounds["survey"] <= now < self.bounds["deadline"]:
                just_sent = set(await self._send_polls(now))
            if self.bounds["reminder"] <= now < self.bounds["deadline"]:
                await self._send_reminders(now, just_sent)
        if (
            self.b_enabled
            and now >= self.bounds["deadline"]
            and self._has_frozen_plan(self._cycle_row())
        ):
            if now < self.bounds["summary_until"]:
                await self._freeze_summary(now)
                if self.mode == "pilot":
                    await self._publish_summary(now)
                if not self._cycle_row()["pre_snapshot_json"]:
                    await self._capture_pre_snapshot(now)
            else:
                # запоздалая автоматическая сводка после полуночи запрещена:
                # только диагностика (один раз за цикл), без публикации
                if self.mode == "pilot":
                    target = (
                        f"{getattr(self.settings, 'target_chat_id', None)}:"
                        f"{getattr(self.settings, 'target_thread_id', None)}"
                    )
                    summary_akey = action_key("summary", self.pilot_date, target)
                    flag = f"yougile_summary_missed:{self.cycle_date_str()}"
                    with self.repo.tx() as c:
                        srow = c.execute(
                            "SELECT state FROM yougile_delivery WHERE action_key=?",
                            (summary_akey,),
                        ).fetchone()
                        published = bool(srow and srow["state"] == "delivered")
                        frow = c.execute("SELECT value FROM meta WHERE key=?", (flag,)).fetchone()
                        if not published and not (frow and frow["value"] == "1"):
                            c.execute(
                                "INSERT INTO event_log(at, kind, detail) VALUES(?,?,?)",
                                (
                                    _py_iso(now),
                                    "yougile_summary_missed",
                                    f"cycle={self.cycle_date_str()} reason=after_window",
                                ),
                            )
                            c.execute(
                                "INSERT INTO meta(key,value) VALUES(?,?)"
                                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                (flag, "1"),
                            )
        # 3. протокол (контур A) — не раньше среды 06:00, bounded retries до 12:00
        if self.a_enabled and self.bounds["protocol"] <= now <= self.bounds["protocol_retry_until"]:
            await self._run_protocol(now)

    # ==== наблюдаемость ====
    def status(self) -> dict:
        """Безопасный агрегат без текстов ответов и приватных идентификаторов."""
        self.sync_cycle()
        row = self._cycle_row()
        actions = self.repo.conn.execute(
            "SELECT kind, state, COUNT(*) AS n FROM yougile_delivery WHERE cycle_date=?"
            " AND action_key NOT IN (SELECT claimed_key FROM yougile_delivery WHERE claimed_key IS NOT NULL)"
            " GROUP BY kind, state ORDER BY kind, state",
            (self.cycle_date_str(),),
        ).fetchall()
        out: dict[str, Any] = {
            "mode": self.mode,
            "recurring": self.recurring,
            "a_enabled": self.a_enabled,
            "b_enabled": self.b_enabled,
            "pilot_date": self.cycle_date_str(),
            "cycle_present": row is not None,
            "actions": {f"{r['kind']}:{r['state']}": r["n"] for r in actions},
        }
        if row is not None:
            out["plan_frozen"] = bool(row["plan_json"])
            out["summary_frozen"] = bool(row["summary_snapshot"])
            out["protocol_state"] = row["protocol_state"] or ""
            if row["plan_json"]:
                with contextlib.suppress(Exception):
                    out["counters"] = json.loads(row["plan_json"]).get("counters", {})
            if row["summary_snapshot"]:
                with contextlib.suppress(Exception):
                    out["summary_counters"] = json.loads(row["summary_snapshot"]).get(
                        "counters", {}
                    )
        return out


def _status_cli() -> None:
    """Короткая read-only сводка состояния пилота (без секретов и текстов)."""
    import argparse
    import sqlite3
    from pathlib import Path as _Path

    from .clock import SystemClock
    from .config import Settings

    ap = argparse.ArgumentParser(description="YouGile pilot read-only status")
    ap.add_argument("--status", action="store_true", required=True)
    ap.add_argument("--db", default=None)
    args = ap.parse_args()
    s = Settings.from_env()
    db = args.db or s.db_path
    conn = sqlite3.connect(f"file:{_Path(db).resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    p = YougilePilot(Repo(conn), None, s, SystemClock())
    print(json.dumps(p.status(), ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    _status_cli()
