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
    data: Any,
    expected_date: str | None = None,
    expected_version: int | None = None,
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
    if (
        not isinstance(checksum, str)
        or len(checksum) != 64
        or any(c not in "0123456789abcdef" for c in checksum)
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
            ver > 1
            and ver == expected_version
            and checksum == expected_checksum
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
            import os

            from .yougile.config import YouGileConfig

            base = getattr(settings, "yougile_team_base", None) or os.environ.get(
                "SECRETARY_YOUGILE_TEAM_BASE"
            )
            if base:
                self.config = YouGileConfig(
                    team_base=str(base).strip().rstrip("/"),
                    team_base_provenance="owner_copied_link",
                )
            else:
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

            src = MCPSource.from_env(config=self.config)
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
        planner = SurveyPlanner(
            resolver=resolver,
            config=self.config,
            admin_id=getattr(self.settings, "admin_user_id", None),
        )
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
            ).fetchone()
            is not None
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
            c.execute(
                "INSERT OR IGNORE INTO yougile_plan_versions"
                "(cycle_date, plan_version, plan_json, checksum, frozen_at, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (
                    self.cycle_date_str(),
                    plan_ver,
                    serialized,
                    payload["checksum"],
                    _py_iso(now),
                    _py_iso(now),
                ),
            )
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

    # ==== 0.2.1: версионное согласование активного плана ====
    def _reconcile_prepare(
        self,
        now: datetime,
        *,
        live_tasks: dict[str, Any],
        reason: str = "0.2.1-assignment-fix",
        revoked_norm: str = "",
        revoked_uid: int | None = None,
    ) -> dict:
        """Собрать v+1 из активного плана без новых карточек и без потери ответов."""
        from .surveys.identity import IdentityResolver, normalize_name
        from .surveys.plan_reconcile import reconcile as reconcile_answers
        from .surveys.planning import SurveyPlanner, collect_assignees_compat

        cycle = self._cycle_row()
        if cycle is None:
            raise ValueError("cycle-missing")
        old, err = self._read_frozen_plan(cycle)
        if old is None:
            raise ValueError(f"active-plan-invalid:{err}")
        old_version = int(old["plan_version"])
        new_version = old_version + 1
        roster = self._roster()
        resolver = IdentityResolver(roster, yougile_user_map=self._user_map())
        planner = SurveyPlanner(
            resolver=resolver,
            config=self.config,
            admin_id=getattr(self.settings, "admin_user_id", None),
        )
        diagnostics = list(old.get("diagnostics") or [])
        changed: list[str] = []
        refreshed: list[str] = []
        items: list[dict] = []
        revoke_norm = str(revoked_norm or "").strip()
        revoke_filter = bool(revoke_norm)

        def _drop_revoked(row_in: dict) -> tuple[dict, bool]:
            if not revoke_filter:
                return row_in, False
            refs_in = list(row_in.get("assignees") or [])
            kept_refs = []
            removed_here = False
            for p in refs_in:
                same_name = normalize_name(str(p.get("raw_name") or "")) == revoke_norm
                same_member = revoked_uid is None or p.get("member_tg_id") in (
                    None,
                    int(revoked_uid),
                )
                if same_name and same_member:
                    removed_here = True
                    # Keep the original name evidence in newer plan versions;
                    # only the revoked Telegram mapping is stripped, so a
                    # future summary can say "known name, not polled" instead
                    # of inventing a person or calling the card unassigned.
                    evidence = dict(p)
                    evidence["member_tg_id"] = None
                    evidence["member_display_name"] = None
                    evidence["status"] = "unknown_person"
                    kept_refs.append(evidence)
                else:
                    kept_refs.append(p)
            if not removed_here:
                return row_in, False
            out = dict(row_in)
            out["assignees"] = kept_refs
            still = bool(revoked_uid) and any(
                p.get("member_tg_id") == int(revoked_uid) for p in kept_refs
            )
            if not still:
                out["assignments"] = [
                    a
                    for a in (row_in.get("assignments") or [])
                    if a.get("tg_user_id") != int(revoked_uid or 0)
                ]
            return out, True

        for item in old["items"]:
            row = dict(item)
            uuid = str(item["task_uuid"])
            pid = item.get("public_id")
            task = live_tasks.get(uuid)
            url = self._ui().card_url(getattr(self.config, "team_base", None), pid)
            row["url"] = url
            if task is None:
                diagnostics.append(
                    {
                        "code": "RECONCILE_TASK_UNAVAILABLE",
                        "message": f"{pid}: карточка недоступна в read-only источнике; назначения сохранены из v{old_version}",
                    }
                )
                row, dropped = _drop_revoked(row)
                if dropped:
                    diagnostics.append(
                        {
                            "code": "RECONCILE_REVOKED_ASSIGNMENT",
                            "message": f"{pid}: назначение отозванного имени исключено из сохранённой строки",
                        }
                    )
                    refreshed.append(str(pid or uuid))
                items.append(row)
                continue
            live_col = self.config.column_title(task.column_id or "") if task.column_id else None
            if (
                str(task.public_id or "") != str(pid or "")
                or str(task.title or "") != str(item.get("title") or "")
                or live_col != item.get("column_title")
            ):
                changed.append(str(pid or uuid))
                diagnostics.append(
                    {
                        "code": "RECONCILE_CARD_CHANGED",
                        "message": f"{pid}: карточка изменилась после заморозки; назначения сохранены из v{old_version}",
                    }
                )
                row, dropped = _drop_revoked(row)
                if dropped:
                    diagnostics.append(
                        {
                            "code": "RECONCILE_REVOKED_ASSIGNMENT",
                            "message": f"{pid}: назначение отозванного имени исключено из сохранённой строки",
                        }
                    )
                    refreshed.append(str(pid or uuid))
                items.append(row)
                continue
            refs, sources = collect_assignees_compat(task, resolver)
            assignments, code = planner._build_assignments(task, sources)
            if code == "CONFLICTING_ASSIGNMENT":
                diagnostics.append(
                    {
                        "code": "RECONCILE_CONFLICTING_ASSIGNMENT",
                        "message": f"{pid}: конфликт ответственного стикера и нативного назначения; карточка не доставляется",
                    }
                )
            row["assignees"] = [
                {
                    "raw_name": p.raw_name,
                    "member_tg_id": p.member_tg_id,
                    "member_display_name": p.member_display_name,
                    "status": p.status.value,
                }
                for p in refs
            ]
            row["assignments"] = [
                {
                    "tg_user_id": a.tg_user_id,
                    "identity_status": a.identity_status,
                    "admitted": a.admitted,
                    "can_dm": a.can_dm,
                    "delivery_eligible": a.delivery_eligible,
                    "excluded_reason": a.excluded_reason,
                    "source_kind": a.source_kind,
                }
                for a in assignments
            ]
            row["merge_code"] = code
            row, dropped = _drop_revoked(row)
            if dropped:
                diagnostics.append(
                    {
                        "code": "RECONCILE_REVOKED_ASSIGNMENT",
                        "message": f"{pid}: назначение отозванного имени исключено после пересборки",
                    }
                )
            refreshed.append(str(pid or uuid))
            items.append(row)
        # готовые получатели — только по подтверждённым и допущенным
        ready: dict[int, list[dict]] = {}
        for item in items:
            for a in item.get("assignments", []):
                if a.get("delivery_eligible") is True:
                    tid = a.get("tg_user_id")
                    if isinstance(tid, int) and not isinstance(tid, bool) and tid > 0:
                        ready.setdefault(tid, []).append(
                            {
                                "task_uuid": item["task_uuid"],
                                "public_id": item.get("public_id"),
                                "title": item.get("title"),
                                "url": item.get("url"),
                                "column_title": item.get("column_title"),
                            }
                        )
        payload = dict(old)
        payload.pop("checksum", None)
        payload["plan_version"] = new_version
        payload["counters"] = _plan_counters(
            items,
            list(old.get("selection_rows") or []),
            list(old.get("excluded") or []),
            len(ready),
        )
        payload["items"] = items
        payload["ready_recipients"] = [
            {"tg_user_id": tid, "items": its} for tid, its in sorted(ready.items())
        ]
        payload["diagnostics"] = diagnostics
        payload["reconciled_from_version"] = old_version
        payload["reconciled_at"] = _py_iso(now)
        payload["reconciliation_reason"] = reason
        payload["reconciliation_source"] = "read_only_snapshot_at_reconcile"
        payload["reconciliation_refreshed"] = refreshed
        payload["reconciliation_preserved"] = changed
        payload["checksum"] = _plan_checksum(payload)
        old_assigns = [
            {"task_uuid": it["task_uuid"], "tg_user_id": a["tg_user_id"]}
            for it in old["items"]
            for a in it.get("assignments", [])
            if isinstance(a.get("tg_user_id"), int) and not isinstance(a.get("tg_user_id"), bool)
        ]
        new_assigns = [
            {"task_uuid": it["task_uuid"], "tg_user_id": a["tg_user_id"]}
            for it in items
            for a in it.get("assignments", [])
            if isinstance(a.get("tg_user_id"), int) and not isinstance(a.get("tg_user_id"), bool)
        ]
        answer_rows = [
            dict(r)
            for r in self.repo.conn.execute(
                "SELECT * FROM yougile_answers WHERE cycle_date=? AND plan_version=?",
                (self.cycle_date_str(), old_version),
            ).fetchall()
        ]
        plan_copy = reconcile_answers(
            old_assigns,
            new_assigns,
            answer_rows,
            cycle_date=self.cycle_date_str(),
            old_version=old_version,
            new_version=new_version,
        )
        kept = {tuple(x) for x in plan_copy["kept"]}
        comments_rows = [
            dict(r)
            for r in self.repo.conn.execute(
                "SELECT * FROM yougile_task_comments WHERE cycle_date=? AND plan_version=?",
                (self.cycle_date_str(), old_version),
            ).fetchall()
            if (str(r["task_uuid"]), int(r["tg_user_id"])) in kept
        ]
        for row in comments_rows:
            row["plan_version"] = new_version
        old_polls = {
            int(r["tg_user_id"]): dict(r)
            for r in self.repo.conn.execute(
                "SELECT * FROM yougile_polls WHERE cycle_date=? AND version=?",
                (self.cycle_date_str(), old_version),
            ).fetchall()
        }
        return {
            "old": old,
            "old_version": old_version,
            "new_version": new_version,
            "payload": payload,
            "answers_to_copy": plan_copy["answers_to_copy"],
            "comments_to_copy": comments_rows,
            "kept": plan_copy["kept"],
            "added": plan_copy["added"],
            "removed": plan_copy["removed"],
            "old_polls": old_polls,
            "old_checksum": cycle["plan_checksum"],
            "old_plan_json": cycle["plan_json"],
            "old_frozen_at": cycle["plan_frozen_at"],
            "reason": reason,
            "changed_cards": changed,
            "refreshed_cards": refreshed,
        }

    def activate_reconciled_plan(self, prepared: dict, now: datetime) -> dict:
        """Транзакционно активировать v+1; повтор идемпотентен."""
        payload = prepared["payload"]
        old = prepared["old"]
        old_version = int(prepared["old_version"])
        new_version = int(prepared["new_version"])
        serialized = json.dumps(payload, ensure_ascii=False, indent=1, allow_nan=False)
        new_ready = {int(r["tg_user_id"]): r["items"] for r in payload["ready_recipients"]}
        old_ready = {int(r["tg_user_id"]): r["items"] for r in old["ready_recipients"]}
        old_polls = prepared["old_polls"]
        result = {"status": "noop", "old_version": old_version, "new_version": new_version}
        with self.repo.tx() as c:
            cur = c.execute(
                "SELECT * FROM yougile_cycles WHERE cycle_date=?", (self.cycle_date_str(),)
            ).fetchone()
            if cur is None:
                raise ValueError("cycle-missing")
            if int(cur["plan_version"] or 0) == new_version:
                if cur["plan_checksum"] == payload["checksum"]:
                    result = {"status": "already_active", "version": new_version}
                    return result
                raise ValueError("active-version-conflict")
            if int(cur["plan_version"] or 0) != old_version:
                raise ValueError("active-version-changed")
            if cur["plan_checksum"] != prepared["old_checksum"]:
                raise ValueError("active-plan-changed")
            # история старой версии и новая версия
            c.execute(
                "INSERT OR IGNORE INTO yougile_plan_versions"
                "(cycle_date, plan_version, plan_json, checksum, frozen_at, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (
                    self.cycle_date_str(),
                    old_version,
                    str(cur["plan_json"]),
                    str(cur["plan_checksum"]),
                    str(cur["plan_frozen_at"] or _py_iso(now)),
                    _py_iso(now),
                ),
            )
            c.execute(
                "INSERT OR IGNORE INTO yougile_plan_versions"
                "(cycle_date, plan_version, plan_json, checksum, frozen_at, created_at)"
                " VALUES(?,?,?,?,?,?)",
                (
                    self.cycle_date_str(),
                    new_version,
                    serialized,
                    payload["checksum"],
                    _py_iso(now),
                    _py_iso(now),
                ),
            )
            c.execute(
                "UPDATE yougile_cycles SET plan_json=?, plan_checksum=?, plan_version=?,"
                " updated_at=? WHERE cycle_date=? AND plan_version=? AND plan_checksum=?",
                (
                    serialized,
                    payload["checksum"],
                    new_version,
                    _py_iso(now),
                    self.cycle_date_str(),
                    old_version,
                    prepared["old_checksum"],
                ),
            )
            if c.execute("SELECT changes()").fetchone()[0] != 1:
                raise ValueError("activation-race")
            for row in prepared["answers_to_copy"]:
                c.execute(
                    "INSERT OR IGNORE INTO yougile_answers"
                    "(cycle_date, plan_version, task_uuid, tg_user_id, status, comment,"
                    " answered_at, updated_at, source_update_id, status_update_id,"
                    " comment_update_id, status_updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        self.cycle_date_str(),
                        new_version,
                        row["task_uuid"],
                        int(row["tg_user_id"]),
                        row["status"],
                        row.get("comment"),
                        row["answered_at"],
                        row["updated_at"],
                        row.get("source_update_id"),
                        row.get("status_update_id"),
                        row.get("comment_update_id"),
                        row.get("status_updated_at"),
                    ),
                )
            for row in prepared["comments_to_copy"]:
                c.execute(
                    "INSERT OR IGNORE INTO yougile_task_comments"
                    "(cycle_date, plan_version, task_uuid, tg_user_id, comment,"
                    " comment_update_id, updated_at) VALUES(?,?,?,?,?,?,?)",
                    (
                        self.cycle_date_str(),
                        new_version,
                        row["task_uuid"],
                        int(row["tg_user_id"]),
                        row["comment"],
                        row.get("comment_update_id"),
                        row["updated_at"],
                    ),
                )
            ui = self._ui()
            for tid, items in sorted(new_ready.items()):
                items_json = json.dumps(items, ensure_ascii=False, allow_nan=False)
                old_poll = old_polls.get(tid)
                tasks = self._ui_tasks(items)
                answers = self._ui_answers(tid, new_version)
                view = ui.initial_view(tasks, answers)
                if tid in old_ready and old_poll is not None and old_poll.get("message_id"):
                    # экран уже существует: не отправляем новый опрос, только edit
                    state = (
                        "delivered"
                        if old_poll.get("state") == "delivered"
                        else str(old_poll.get("state") or "delivered")
                    )
                    c.execute(
                        "INSERT OR IGNORE INTO yougile_polls"
                        "(cycle_date, tg_user_id, version, items_json, message_id, state,"
                        " focus_idx, comment_focus, comment_context_update_id,"
                        " refresh_pending, send_started_at, delivered_at, created_at,"
                        " updated_at, view_kind, edit_revision, active_message_id)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            self.cycle_date_str(),
                            tid,
                            new_version,
                            items_json,
                            old_poll.get("message_id"),
                            state,
                            int(view.index or 0),
                            None,
                            old_poll.get("comment_context_update_id"),
                            0,
                            old_poll.get("send_started_at"),
                            old_poll.get("delivered_at"),
                            _py_iso(now),
                            _py_iso(now),
                            view.kind,
                            0,
                            old_poll.get("active_message_id") or old_poll.get("message_id"),
                        ),
                    )
                    # отдельное идемпотентное действие обновления экрана
                    akey = self._poll_action_key("survey_update", tid, new_version)
                    c.execute(
                        "INSERT OR IGNORE INTO yougile_delivery"
                        "(action_key, cycle_date, kind, tg_user_id, state, payload_hash,"
                        " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                        (
                            akey,
                            self.cycle_date_str(),
                            "survey_update",
                            tid,
                            "prepared",
                            _sha256_text(items_json),
                            _py_iso(now),
                            _py_iso(now),
                        ),
                    )
                else:
                    # новый подтверждённый получатель: штатная первичная отправка
                    c.execute(
                        "INSERT OR IGNORE INTO yougile_polls"
                        "(cycle_date, tg_user_id, version, items_json, state, created_at,"
                        " updated_at, view_kind, focus_idx, edit_revision)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (
                            self.cycle_date_str(),
                            tid,
                            new_version,
                            items_json,
                            "prepared",
                            _py_iso(now),
                            _py_iso(now),
                            view.kind,
                            int(view.index or 0),
                            0,
                        ),
                    )
                    akey = self._poll_action_key("survey", tid, new_version)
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
            for tid in sorted(set(old_ready) - set(new_ready)):
                # получатель полностью выпал из плана (например, после отзыва
                # ошибочного WhoIs): отдельное действие retirement обновит
                # только его текущий экран; строка yougile_polls не создаётся,
                # чтобы не нарушать проверку соответствия опросов плану.
                akey = self._poll_action_key("survey_retire", tid, new_version)
                c.execute(
                    "INSERT OR IGNORE INTO yougile_delivery"
                    "(action_key, cycle_date, kind, tg_user_id, state, payload_hash,"
                    " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        akey,
                        self.cycle_date_str(),
                        "survey_retire",
                        tid,
                        "prepared",
                        _sha256_text("retire"),
                        _py_iso(now),
                        _py_iso(now),
                    ),
                )
            c.execute(
                "INSERT INTO event_log(at, kind, detail) VALUES(?,?,?)",
                (
                    _py_iso(now),
                    "yougile_plan_reconciled",
                    f"cycle={self.cycle_date_str()} from=v{old_version} to=v{new_version}"
                    f" kept={len(prepared['kept'])} added={len(prepared['added'])}"
                    f" removed={len(prepared['removed'])} reason={prepared['reason']}",
                ),
            )
            result = {
                "status": "activated",
                "old_version": old_version,
                "new_version": new_version,
                "kept": len(prepared["kept"]),
                "added": len(prepared["added"]),
                "removed": len(prepared["removed"]),
                "checksum": payload["checksum"],
                "ready_recipients": sorted(new_ready),
            }
        # история и артефакт (вне критической секции; ошибка записи не отменяет БД)
        try:
            art = self._art_dir()
            art.mkdir(parents=True, exist_ok=True)
            old_path = art / f"plan-v{old_version}.json"
            if not old_path.exists() and prepared.get("old_plan_json"):
                _write_private(old_path, str(prepared["old_plan_json"]))
            _write_private(art / f"plan-v{new_version}.json", serialized)
            _write_private(art / "plan.json", serialized)
        except Exception as exc:  # noqa: BLE001
            log.warning("reconcile artifact write failed: %s", type(exc).__name__)
        self.repo.log(
            "yougile_plan_reconciled",
            f"cycle={self.cycle_date_str()} from=v{old_version} to=v{new_version}"
            f" kept={result.get('kept')} added={result.get('added')} removed={result.get('removed')}",
        )
        return result

    def rollback_plan_version(self, target_version: int, now: datetime) -> dict:
        """Вернуть активную версию из истории; ответы новых версий не трогаем."""
        with self.repo.tx() as c:
            row = c.execute(
                "SELECT * FROM yougile_plan_versions WHERE cycle_date=? AND plan_version=?",
                (self.cycle_date_str(), int(target_version)),
            ).fetchone()
            if row is None:
                raise ValueError("version-not-found")
            c.execute(
                "UPDATE yougile_cycles SET plan_json=?, plan_checksum=?, plan_version=?,"
                " updated_at=? WHERE cycle_date=?",
                (
                    row["plan_json"],
                    row["checksum"],
                    int(target_version),
                    _py_iso(now),
                    self.cycle_date_str(),
                ),
            )
            c.execute(
                "INSERT INTO event_log(at, kind, detail) VALUES(?,?,?)",
                (
                    _py_iso(now),
                    "yougile_plan_rollback",
                    f"cycle={self.cycle_date_str()} to=v{target_version}",
                ),
            )
        return {"status": "rolled_back", "version": int(target_version)}

    async def _send_plan_retires(self, now: datetime) -> list[int]:
        """Погасить экраны получателей, полностью выпавших из новой версии плана."""
        ui = self._ui()
        rows = self.repo.conn.execute(
            "SELECT action_key, tg_user_id FROM yougile_delivery"
            " WHERE cycle_date=? AND kind='survey_retire'"
            " AND state IN ('prepared','sending') ORDER BY tg_user_id",
            (self.cycle_date_str(),),
        ).fetchall()
        done: list[int] = []
        for act in rows:
            tid = int(act["tg_user_id"])
            akey = str(act["action_key"])
            ver = _poll_version_from_action_key(akey)
            if ver is None or ver != int(self._cycle_row()["plan_version"] or 0):
                continue
            if now >= self.bounds["deadline"] or not self._may_send(tid):
                continue
            if not self._claim_action(akey, now):
                continue
            own = self.repo.get_ui_owner(tid)
            mid = int(own["message_id"]) if own is not None else None
            if not mid:
                self._finish_action(akey, now, state="not_delivered")
                continue
            screen = ui.render_menu(
                [],
                {},
                tag=self._ui_tag(),
                version=ver,
                editable=self._ui_editable(now),
            )
            sent = await self._ui_deliver(
                tid, ver, screen, allow_send=False, message_id=mid, now=now
            )
            if sent is None:
                self._finish_action(akey, now, state="failed", error="retire_edit_failed")
                continue
            self._ui_set_state(tid, ver, kind="menu", message_id=int(sent), now=now)
            self._finish_action(akey, now, state="delivered")
            done.append(tid)
        return done

    async def _send_plan_updates(self, now: datetime) -> list[int]:
        """Идемпотентно обновить существующие экраны после активации v+1."""
        cycle = self._cycle_row()
        plan, err = self._read_frozen_plan(cycle)
        if plan is None:
            return []
        ver = int(plan["plan_version"])
        rows = self.repo.conn.execute(
            "SELECT * FROM yougile_delivery WHERE cycle_date=? AND kind='survey_update'"
            " AND state='prepared' ORDER BY tg_user_id",
            (self.cycle_date_str(),),
        ).fetchall()
        updated: list[int] = []
        for act in rows:
            if _poll_version_from_action_key(act["action_key"]) != ver:
                continue
            tid = int(act["tg_user_id"])
            poll = self._ui_poll_row(tid, ver)
            if poll is None or poll["state"] != "delivered" or not poll["message_id"]:
                continue
            mid = int(poll["active_message_id"] or poll["message_id"])
            akey = act["action_key"]
            if not self._may_send(tid):
                self._finish_action(
                    akey,
                    now,
                    state="not_delivered",
                    error="not_admitted",
                    from_states=("prepared", "sending"),
                )
                continue
            if not self._claim_action(akey, now):
                continue
            now = self._fresh_now(now)
            if not self._poll_is_current(poll, cycle):
                self._finish_action(akey, now, state="prepared", error="poll_changed")
                break
            if now >= self.bounds["deadline"]:
                self._finish_action(akey, now, state="not_delivered", error="deadline")
                continue
            items = json.loads(poll["items_json"])
            state = self._ui_state(tid, ver)
            screen = self._ui_screen_for_state(
                tid,
                ver,
                state,
                self._ui_tasks(items),
                self._ui_answers(tid, ver),
                now=now,
                plan_present=True,
                delivery_state="delivered",
            )
            try:
                await self.api.edit_message_text(
                    tid,
                    mid,
                    screen.text,
                    screen.reply_markup,
                    parse_mode=screen.parse_mode,
                    disable_web_page_preview=True,
                )
            except asyncio.CancelledError:
                self._finish_action(
                    akey,
                    self._fresh_now(now),
                    state="delivery_unknown",
                    error="cancelled_in_edit",
                )
                raise
            except Exception as exc:
                desc = str(getattr(exc, "description", "") or exc).lower()
                if "not modified" in desc:
                    self._finish_action(
                        akey,
                        now,
                        state="delivered",
                        message_id=mid,
                        kind="survey_update",
                        tg_user_id=tid,
                    )
                    updated.append(tid)
                    continue
                status = int(getattr(exc, "status", 0) or 0)
                if status == 400 and ("not found" in desc or "message to edit" in desc):
                    # окончательно недоступный старый экран: один заменяющий
                    try:
                        msg = await self.api.send_message(
                            tid,
                            screen.text,
                            screen.reply_markup,
                            parse_mode=screen.parse_mode,
                            disable_web_page_preview=True,
                        )
                        new_mid = int(msg["message_id"])
                        self._finish_action(
                            akey,
                            now,
                            state="delivered",
                            message_id=new_mid,
                            kind="survey_update",
                            tg_user_id=tid,
                        )
                        self._ui_set_state(
                            tid,
                            ver,
                            kind=state.get("kind") or "menu",
                            index=int(state.get("index") or 0),
                            revision=bool(state.get("revision")),
                            comment_focus=None,
                            message_id=new_mid,
                            now=now,
                        )
                        updated.append(tid)
                    except Exception as exc2:  # noqa: BLE001
                        self._retry_or_fail(akey, now, exc2, self.bounds["deadline"])
                    continue
                self._retry_or_fail(akey, now, exc, self.bounds["deadline"])
                continue
            self._finish_action(
                akey,
                now,
                state="delivered",
                message_id=mid,
                kind="survey_update",
                tg_user_id=tid,
            )
            updated.append(tid)
        return updated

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

    @staticmethod
    def _protocol_item_keys(payload: dict, base: str, *, attachment: bool) -> list[str]:
        parts = payload.get("parts") if isinstance(payload, dict) else None
        if isinstance(parts, list) and parts:
            keys = [f"{base}:part:{i + 1}:{len(parts)}" for i in range(len(parts))]
        else:
            keys = [base]
        if attachment:
            keys.append(f"{base}:attachment")
        return keys

    def _settle_protocol_strict_text(self, now: datetime, base: str, target: str) -> None:
        """Close a leftover :strict_text row when the cycle is already terminal."""
        with self.repo.tx() as c:
            c.execute(
                "UPDATE yougile_delivery SET state=?, last_error=COALESCE(last_error, ?),"
                " owner_pid=NULL, claimed_key=NULL, updated_at=?"
                " WHERE action_key=? AND state IN ('prepared','retry','sending')",
                (target, "protocol_closed", _py_iso(now), base + ":strict_text"),
            )

    def _sync_protocol_state_from_ledger(self, now: datetime) -> None:
        row = self._cycle_row()
        if row is None:
            return
        chat_id = getattr(self.settings, "target_chat_id", None)
        if chat_id is None:
            return
        thread_id = getattr(self.settings, "target_thread_id", None)
        base = action_key("protocol", self.pilot_date, f"{chat_id}:{thread_id}")
        current = row["protocol_state"] or ""
        if current in ("delivered", "delivery_unknown", "rich_rejected"):
            self._settle_protocol_strict_text(
                now, base, "not_delivered" if current == "rich_rejected" else current
            )
            return
        if current not in ("ready", "sending", "retry", "not_delivered"):
            return
        try:
            payload = json.loads(row["protocol_rich_json"] or "{}")
            meta = json.loads(row["protocol_meta"] or "{}")
        except (TypeError, ValueError):
            payload, meta = {}, {}
        info = meta.get("info") if isinstance(meta, dict) else None
        attachment = bool(info.get("requires_attachment")) if isinstance(info, dict) else False
        # A used old-renderer fallback is itself the authoritative delivery,
        # but a required full-text attachment must also be delivered.
        fb = self.repo.conn.execute(
            "SELECT state FROM yougile_delivery WHERE action_key=?", (base + ":fallback",)
        ).fetchone()
        if fb is not None:
            if fb["state"] == "delivered":
                if attachment:
                    arow = self.repo.conn.execute(
                        "SELECT state FROM yougile_delivery WHERE action_key=?",
                        (base + ":attachment",),
                    ).fetchone()
                    astate = arow["state"] if arow else "prepared"
                    if astate == "delivery_unknown":
                        target = "delivery_unknown"
                    elif astate in ("not_delivered", "rich_rejected"):
                        target = "not_delivered"
                    elif astate == "delivered":
                        target = "delivered"
                    else:
                        return
                else:
                    target = "delivered"
                self._settle_protocol_strict_text(now, base, target)
                if current != target:
                    self._update_cycle(now, protocol_state=target)
                return
            if fb["state"] == "delivery_unknown":
                self._settle_protocol_strict_text(now, base, "delivery_unknown")
                if current != "delivery_unknown":
                    self._update_cycle(now, protocol_state="delivery_unknown")
                return
            if fb["state"] in ("not_delivered", "rich_rejected"):
                self._settle_protocol_strict_text(now, base, "not_delivered")
                if current != "not_delivered":
                    self._update_cycle(now, protocol_state="not_delivered")
                return
            if fb["state"] in ("prepared", "retry", "sending"):
                return
        keys = self._protocol_item_keys(payload, base, attachment=attachment)
        rows = {
            r["action_key"]: r["state"]
            for r in self.repo.conn.execute(
                "SELECT action_key, state FROM yougile_delivery WHERE action_key IN ("
                + ",".join("?" for _ in keys)
                + ")",
                tuple(keys),
            )
        }
        if not rows:
            if current == "not_delivered":
                self._settle_protocol_strict_text(now, base, "not_delivered")
            return
        states = [rows.get(k) for k in keys]
        if all(s == "delivered" for s in states):
            target = "delivered"
        elif any(s == "delivery_unknown" for s in states):
            target = "delivery_unknown"
        elif any(s == "rich_rejected" for s in states):
            target = "rich_rejected"
        elif any(s == "not_delivered" for s in states):
            target = "not_delivered"
        else:
            if current == "not_delivered":
                self._settle_protocol_strict_text(now, base, "not_delivered")
            return
        if target == "rich_rejected":
            self._settle_protocol_strict_text(now, base, "not_delivered")
        else:
            self._settle_protocol_strict_text(now, base, target)
        if current != target:
            self._update_cycle(now, protocol_state=target)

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
            explicit = getattr(exc, "retry_after", None)
            if isinstance(explicit, int) and explicit > 0:
                delay = max(5, min(explicit, 86400))
            else:
                with contextlib.suppress(Exception):
                    import re

                    m = re.search(r"retry[\s_]+after[^0-9]*(\d+)", desc.lower())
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
        if status == 408:
            # Request Timeout is ambiguous: the server may have accepted the
            # request; never resend automatically or try a fallback renderer.
            self._finish_action(akey, now, state="delivery_unknown", error=f"{status}:{desc_short}")
            return "delivery_unknown"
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

    # ==== 0.2.1: единый UI опросов (источник истины — активный план) ====
    def _ui(self):
        from .surveys import ui_render

        return ui_render

    def _ui_tag(self) -> str:
        return self._cycle_tag()

    def _ui_tasks(self, items: list[dict]) -> list:
        ui = self._ui()
        return [ui.Task.from_item(it) for it in items]

    def _ui_answers(self, tg_id: int, version: int) -> dict:
        ui = self._ui()
        out: dict[str, object] = {}
        for row in self.repo.conn.execute(
            "SELECT task_uuid, status, comment FROM yougile_answers"
            " WHERE cycle_date=? AND plan_version=? AND tg_user_id=?",
            (self.cycle_date_str(), version, tg_id),
        ):
            out[row["task_uuid"]] = ui.Answer(row["status"], str(row["comment"] or ""))
        for row in self.repo.conn.execute(
            "SELECT task_uuid, comment FROM yougile_task_comments"
            " WHERE cycle_date=? AND plan_version=? AND tg_user_id=?",
            (self.cycle_date_str(), version, tg_id),
        ):
            prev = out.get(row["task_uuid"])
            if prev is None:
                out[row["task_uuid"]] = ui.Answer(None, str(row["comment"] or ""))
            elif not prev.comment:
                out[row["task_uuid"]] = ui.Answer(prev.status, str(row["comment"] or ""))
        return out

    def _ui_deadline(self) -> datetime:
        return self.bounds["deadline"]

    def _ui_editable(self, now: datetime) -> bool:
        local = now.astimezone(MSK)
        return local < self._ui_deadline()

    def _ui_poll_row(self, tg_id: int, version: int) -> Any | None:
        return self.repo.conn.execute(
            "SELECT * FROM yougile_polls WHERE cycle_date=? AND tg_user_id=? AND version=?",
            (self.cycle_date_str(), tg_id, version),
        ).fetchone()

    def _ui_screen_row(self, tg_id: int, version: int) -> Any | None:
        return self.repo.conn.execute(
            "SELECT * FROM yougile_ui_screens WHERE cycle_date=? AND tg_user_id=? AND version=?",
            (self.cycle_date_str(), tg_id, version),
        ).fetchone()

    def _ui_state(self, tg_id: int, version: int) -> dict:
        poll = self._ui_poll_row(tg_id, version)
        if poll is not None:
            kind = str(poll["view_kind"] or "task")
            idx = int(poll["focus_idx"] or 0)
            rev = bool(poll["edit_revision"])
            cf = poll["comment_focus"]
            ctx = poll["comment_context_update_id"]
            mid = poll["active_message_id"] or poll["message_id"]
            if cf is not None:
                kind, idx = "comment", int(cf)
            fields = {
                "kind": kind,
                "index": idx,
                "revision": rev,
                "comment_focus": None if cf is None else int(cf),
                "ctx": ctx,
                "message_id": mid,
                "poll": poll,
            }
            own = self.repo.get_ui_owner(tg_id)
            if own and str(own.get("kind") or "").startswith("yougile:") and own.get("message_id"):
                fields["message_id"] = int(own["message_id"])
            return fields
        row = self._ui_screen_row(tg_id, version)
        if row is None:
            return {
                "kind": "menu",
                "index": 0,
                "revision": False,
                "comment_focus": None,
                "ctx": None,
                "message_id": None,
                "poll": None,
            }
        kind = str(row["view_kind"] or "menu")
        idx = int(row["view_index"] or 0)
        cf = row["comment_focus"]
        if cf is not None:
            kind, idx = "comment", int(cf)
        mid = row["message_id"]
        own = self.repo.get_ui_owner(tg_id)
        if own and str(own.get("kind") or "").startswith("yougile:") and own.get("message_id"):
            mid = int(own["message_id"])
        fields = {
            "kind": kind,
            "index": idx,
            "revision": bool(row["edit_revision"]),
            "comment_focus": None if cf is None else int(cf),
            "ctx": row["comment_context_update_id"],
            "message_id": mid,
            "poll": None,
        }
        return fields

    def _ui_set_state(
        self,
        tg_id: int,
        version: int,
        *,
        kind: str,
        index: int = 0,
        revision: bool = False,
        comment_focus: int | None = None,
        ctx: Any = ...,
        message_id: int | None = None,
        now: datetime | None = None,
    ) -> None:
        now = now or self.clock.now()
        ts = _py_iso(now)
        poll = self._ui_poll_row(tg_id, version)
        if poll is not None:
            if ctx is ...:
                self.repo.conn.execute(
                    "UPDATE yougile_polls SET focus_idx=?, comment_focus=?, view_kind=?,"
                    " edit_revision=?, active_message_id=COALESCE(?, active_message_id),"
                    " updated_at=? WHERE cycle_date=? AND tg_user_id=? AND version=?",
                    (
                        int(index if index is not None else 0),
                        comment_focus,
                        kind,
                        1 if revision else 0,
                        message_id,
                        ts,
                        self.cycle_date_str(),
                        tg_id,
                        version,
                    ),
                )
            else:
                self.repo.conn.execute(
                    "UPDATE yougile_polls SET focus_idx=?, comment_focus=?, view_kind=?,"
                    " edit_revision=?, active_message_id=COALESCE(?, active_message_id),"
                    " comment_context_update_id=?, updated_at=?"
                    " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                    (
                        int(index if index is not None else 0),
                        comment_focus,
                        kind,
                        1 if revision else 0,
                        message_id,
                        ctx,
                        ts,
                        self.cycle_date_str(),
                        tg_id,
                        version,
                    ),
                )
            self.repo.conn.commit()
            if message_id:
                from .ui_owner import claim as _claim_ui

                _claim_ui(self.repo, tg_id, int(message_id), "yougile:screen")
                self.repo.conn.commit()
            return
        row = self._ui_screen_row(tg_id, version)
        eff_ctx = (None if row is None else row["comment_context_update_id"]) if ctx is ... else ctx
        self.repo.conn.execute(
            "INSERT INTO yougile_ui_screens(cycle_date, version, tg_user_id, message_id,"
            " view_kind, view_index, edit_revision, comment_focus,"
            " comment_context_update_id, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(cycle_date, version, tg_user_id) DO UPDATE SET"
            " message_id=COALESCE(excluded.message_id, message_id),"
            " view_kind=excluded.view_kind, view_index=excluded.view_index,"
            " edit_revision=excluded.edit_revision, comment_focus=excluded.comment_focus,"
            " comment_context_update_id=excluded.comment_context_update_id,"
            " updated_at=excluded.updated_at",
            (
                self.cycle_date_str(),
                version,
                tg_id,
                message_id,
                kind,
                int(index if index is not None else 0),
                1 if revision else 0,
                comment_focus,
                eff_ctx,
                ts,
            ),
        )
        self.repo.conn.commit()
        if message_id:
            from .ui_owner import claim as _claim_ui

            _claim_ui(self.repo, tg_id, int(message_id), "yougile:screen")
            self.repo.conn.execute(
                "UPDATE yougile_polls SET active_message_id=?"
                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                (int(message_id), self.cycle_date_str(), tg_id, version),
            )
            self.repo.conn.commit()

    def _ui_screen_for_state(
        self,
        tg_id: int,
        version: int,
        state: dict,
        tasks: list,
        answers: dict,
        *,
        now: datetime,
        plan_present: bool,
        delivery_state: str | None,
        tasks_exist: bool = True,
    ) -> Any:
        ui = self._ui()
        tag = self._ui_tag()
        editable = self._ui_editable(now)
        kind = state.get("kind") or "menu"
        index = state.get("index")
        note = None
        if plan_present and delivery_state in ("not_delivered", "prepared", "sending"):
            note = "Опрос ещё не доставлен. Доступные поручения — в разделе «Мои поручения»."
        elif plan_present and delivery_state == "delivery_unknown":
            note = "Доставка опроса не подтверждена. Проверь раздел «Мои поручения»."
        if not plan_present and kind != "help":
            screen = ui.render_menu(
                [],
                {},
                tag=tag,
                version=version,
                editable=editable,
                progress_text="План опроса ещё не сформирован.",
            )
        elif kind == "help":
            screen = ui.render_help(
                tag=tag,
                version=version,
                is_admin=int(tg_id) == int(getattr(self.settings, "admin_user_id", 0) or 0),
            )
        elif kind == "task" or kind == "comment":
            if not tasks:
                screen = ui.render_menu(
                    tasks, answers, tag=tag, version=version, editable=editable, note=note
                )
            else:
                idx = int(index or 0)
                if not 0 <= idx < len(tasks):
                    idx = 0
                view = ui.View(kind, idx, bool(state.get("revision")))
                screen = ui.render_task(
                    tasks,
                    answers,
                    view,
                    tag=tag,
                    version=version,
                    team_base=(
                        getattr(self.config, "team_base", None)
                        if getattr(self, "config", None) is not None
                        else None
                    ),
                    editable=editable,
                )
        elif kind == "list":
            screen = ui.render_list(tasks, answers, tag=tag, version=version)
        else:
            screen = ui.render_menu(
                tasks, answers, tag=tag, version=version, editable=editable, note=note
            )
        # 0.2.2: при наличии ожидающих запросов распознавания — вход из меню.
        if kind == "menu":
            from . import yougile_whois

            btn = yougile_whois.menu_button(self.repo, self.cycle_date_str(), int(tg_id))
            if btn is not None:
                rows = screen.reply_markup.get("inline_keyboard")
                if isinstance(rows, list):
                    rows.append([btn])
        return screen

    def _ui_plan_for(self, tg_id: int) -> tuple[dict | None, int, list, str | None, str | None]:
        """(plan, version, tasks, poll_state, error). Без записи и сети."""
        cycle = self._cycle_row()
        if cycle is None:
            return None, 0, [], None, "no-cycle"
        cycle_ver = int(cycle["plan_version"] or 0)
        poll_hint = self._ui_poll_row(tg_id, cycle_ver) if cycle_ver else None
        plan, err = (
            self._read_frozen_plan(cycle, poll=poll_hint)
            if poll_hint is not None
            else self._read_frozen_plan(cycle)
        )
        if plan is None:
            return None, cycle_ver, [], None, err
        # Версия активного цикла — источник истины для записей ответов даже
        # для совместимых планов, где plan_json ещё содержит version=1.
        ver = cycle_ver or int(plan["plan_version"])
        poll = self._ui_poll_row(tg_id, ver)
        tasks: list[dict] = []
        for rec in plan.get("ready_recipients", []):
            if int(rec.get("tg_user_id") or 0) == int(tg_id):
                tasks = list(rec.get("items") or [])
                break
        return plan, ver, tasks, (None if poll is None else str(poll["state"])), None

    async def _ui_deliver(
        self,
        tg_id: int,
        version: int,
        screen: Any,
        *,
        allow_send: bool,
        message_id: int | None,
        now: datetime,
        poll: Any = None,
    ) -> int | None:
        """Edit активный экран; при окончательном отказе — ровно один заменяющий."""
        kwargs = {
            "parse_mode": screen.parse_mode,
            "disable_web_page_preview": True,
        }
        if message_id:
            try:
                await self.api.edit_message_text(
                    tg_id, int(message_id), screen.text, screen.reply_markup, **kwargs
                )
                self.repo.conn.execute(
                    "UPDATE yougile_polls SET refresh_pending=0"
                    " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                    (self.cycle_date_str(), int(tg_id), int(version)),
                )
                self.repo.conn.execute(
                    "UPDATE yougile_ui_screens SET refresh_pending=0"
                    " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                    (self.cycle_date_str(), int(tg_id), int(version)),
                )
                self.repo.conn.commit()
                from .ui_owner import claim as _claim_ui

                _claim_ui(self.repo, tg_id, int(message_id), "yougile:screen")
                self.repo.conn.commit()
                return int(message_id)
            except Exception as exc:  # noqa: BLE001
                if "not modified" in str(exc).lower():
                    self.repo.conn.execute(
                        "UPDATE yougile_polls SET refresh_pending=0"
                        " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                        (self.cycle_date_str(), int(tg_id), int(version)),
                    )
                    self.repo.conn.execute(
                        "UPDATE yougile_ui_screens SET refresh_pending=0"
                        " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                        (self.cycle_date_str(), int(tg_id), int(version)),
                    )
                    self.repo.conn.commit()
                    from .ui_owner import claim as _claim_ui

                    _claim_ui(self.repo, tg_id, int(message_id), "yougile:screen")
                    self.repo.conn.commit()
                    return int(message_id)
                log.info("yougile ui edit failed: %s", type(exc).__name__)
                # Заменяющий экран — только при доказанно окончательном 400
                # «message to edit not found». Прочие 400 (parse entities,
                # can't be edited), 429, 5xx и таймауты не доказывают потерю
                # экрана: слепой дубль запрещён.
                desc = str(getattr(exc, "description", "") or exc).lower()
                status = int(getattr(exc, "status", 0) or 0)
                if not (status == 400 and ("not found" in desc or "message to edit" in desc)):
                    # Неоднозначный/временный сбой edit: не шлём дубль, но
                    # сохраняем намерение обновить экран для следующего тика.
                    self.repo.conn.execute(
                        "UPDATE yougile_polls SET refresh_pending=1"
                        " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                        (self.cycle_date_str(), int(tg_id), int(version)),
                    )
                    self.repo.conn.execute(
                        "UPDATE yougile_ui_screens SET refresh_pending=1"
                        " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                        (self.cycle_date_str(), int(tg_id), int(version)),
                    )
                    self.repo.conn.commit()
                    return None
        if not allow_send:
            return None
        try:
            msg = await self.api.send_message(tg_id, screen.text, screen.reply_markup, **kwargs)
            new_id = int(msg["message_id"])
            old_ids: list[int] = []
            own_before = self.repo.get_ui_owner(tg_id)
            if own_before and own_before.get("message_id"):
                old_ids.append(int(own_before["message_id"]))
            if message_id and int(message_id) not in old_ids:
                old_ids.append(int(message_id))
            self._ui_set_state(
                tg_id,
                version,
                kind=self._ui_state(tg_id, version).get("kind") or "menu",
                index=int(self._ui_state(tg_id, version).get("index") or 0),
                revision=bool(self._ui_state(tg_id, version).get("revision")),
                comment_focus=self._ui_state(tg_id, version).get("comment_focus"),
                message_id=new_id,
                now=now,
            )
            self.repo.conn.execute(
                "UPDATE yougile_polls SET refresh_pending=0"
                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                (self.cycle_date_str(), int(tg_id), int(version)),
            )
            self.repo.conn.execute(
                "UPDATE yougile_ui_screens SET refresh_pending=0"
                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                (self.cycle_date_str(), int(tg_id), int(version)),
            )
            self.repo.conn.commit()
            if old_ids:
                from .ui_owner import retire as _retire_ui

                await _retire_ui(self.api, int(tg_id), old_ids, current=new_id)
            self.repo.log(
                "yougile_ui_replaced",
                f"cycle={self.cycle_date_str()} user={tg_id} version={version} msg={new_id}",
            )
            return new_id
        except Exception as exc:  # noqa: BLE001
            log.warning("yougile ui send failed: %s", type(exc).__name__)
            return None

    def _ui_is_dm_ok(self, tg_id: int) -> bool:
        row = self.repo.conn.execute(
            "SELECT can_dm FROM members WHERE tg_user_id=?", (tg_id,)
        ).fetchone()
        return row is not None and _strict_dm_ok(row["can_dm"])

    def _ui_is_admitted(self, tg_id: int) -> bool:
        row = self.repo.conn.execute(
            "SELECT * FROM members WHERE tg_user_id=?", (tg_id,)
        ).fetchone()
        if row is None:
            return False
        from .membership import is_admitted

        return bool(is_admitted(_PollMember(row), getattr(self.settings, "admin_user_id", None)))

    def start_screen_enabled(self, tg_id: int, now: datetime | None = None) -> bool:
        if not (
            self.mode == "pilot"
            and self.b_enabled
            and self._ui_is_admitted(tg_id)
            and self._ui_is_dm_ok(tg_id)
        ):
            return False
        if now is not None:
            return self.in_window(now)
        return True

    async def show_start(
        self,
        tg_id: int,
        now: datetime,
        *,
        update_id: int | None = None,
        view_kind: str = "menu",
        message_id: int | None = None,
        force_new: bool = False,
        preserve_state: bool = False,
    ) -> bool:
        """Главный экран/список/помощь для допущенного участника пилота."""
        if not self.start_screen_enabled(tg_id):
            # Справка (и вход в админку с неё) не должна пропадать между
            # циклами: вне окна допускаем только её, без доступа к опросу.
            help_allowed = (
                view_kind == "help"
                and self.mode == "pilot"
                and self.b_enabled
                and self._ui_is_admitted(tg_id)
                and self._ui_is_dm_ok(tg_id)
            )
            if not help_allowed:
                return False
        self._ensure_cycle(now)
        plan, ver, items, delivery, err = self._ui_plan_for(tg_id)
        version = ver or int((self._cycle_row() or {})["plan_version"] or 1) or 1
        tasks = self._ui_tasks(items)
        answers = self._ui_answers(tg_id, version)
        state = self._ui_state(tg_id, version)
        ctx = (
            self._ctx_next(state.get("ctx"), update_id)
            if update_id is not None
            else state.get("ctx")
        )
        if preserve_state:
            effective_kind = str(state.get("kind") or view_kind)
            effective_index = int(state.get("index") or 0)
            effective_revision = bool(state.get("revision"))
            effective_focus = state.get("comment_focus")
        else:
            effective_kind = view_kind
            effective_index = 0
            effective_revision = False
            effective_focus = None
        self._ui_set_state(
            tg_id,
            version,
            kind=effective_kind,
            index=effective_index,
            revision=effective_revision,
            comment_focus=effective_focus,
            ctx=ctx,
            now=now,
        )
        state = self._ui_state(tg_id, version)
        screen = self._ui_screen_for_state(
            tg_id,
            version,
            state,
            tasks,
            answers,
            now=now,
            plan_present=plan is not None,
            delivery_state=delivery,
        )
        active = None if force_new else (message_id or state.get("message_id"))
        poll = self._ui_poll_row(tg_id, version)
        sent = await self._ui_deliver(
            tg_id,
            version,
            screen,
            allow_send=True,
            message_id=active,
            now=now,
            poll=poll,
        )
        if sent is not None and (active is None or poll is None):
            self._ui_set_state(
                tg_id,
                version,
                kind=effective_kind,
                index=effective_index,
                revision=effective_revision,
                comment_focus=effective_focus,
                ctx=ctx,
                message_id=sent,
                now=now,
            )
        return sent is not None

    async def restore_current(
        self, tg_id: int, now: datetime, *, message_id: int | None = None
    ) -> bool:
        """Перерисовать текущий контекст (menu/task/help/admin/whois) без сброса."""
        return await self.show_start(tg_id, now, message_id=message_id, preserve_state=True)

    def _poll_screen(
        self, items: list[dict], idx: int, answers: dict[str, dict], version: int = 1
    ) -> tuple[str, dict]:
        """Совместимый рендер карточки 0.2.1 (HTML, без пагинации)."""
        ui = self._ui()
        tasks = self._ui_tasks(items)
        ans = {
            uuid: ui.Answer((row or {}).get("status"), str((row or {}).get("comment") or ""))
            for uuid, row in (answers or {}).items()
        }
        if not tasks:
            screen = ui.render_menu(tasks, ans, tag=self._ui_tag(), version=version)
            return screen.text, screen.reply_markup
        idx = max(0, min(int(idx), len(tasks) - 1))
        screen = ui.render_task(
            tasks,
            ans,
            ui.View("task", idx),
            tag=self._ui_tag(),
            version=version,
            team_base=(
                getattr(self.config, "team_base", None)
                if getattr(self, "config", None) is not None
                else None
            ),
            editable=True,
        )
        return screen.text, screen.reply_markup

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
            data,
            expected_date=self.cycle_date_str(),
            expected_version=version,
            expected_checksum=row["plan_checksum"],
        )
        if err:
            return None, err
        expected = {r["tg_user_id"]: r["items"] for r in data["ready_recipients"]}
        rows = (
            [poll]
            if poll is not None
            else self.repo.conn.execute(
                "SELECT tg_user_id, items_json FROM yougile_polls WHERE cycle_date=? AND version=?",
                (row["cycle_date"], version),
            )
        )
        for stored in rows:
            items = expected.pop(stored["tg_user_id"], None)
            try:
                if (
                    not items
                    or json.loads(stored["items_json"], object_pairs_hook=_no_duplicate_keys)
                    != items
                ):
                    return None, "poll-mismatch"
            except (TypeError, ValueError, RecursionError):
                return None, "bad-poll"
        if poll is None and expected:
            return None, "missing-poll"
        return data, None

    def _poll_is_current(self, poll: Any, cycle: Any) -> bool:
        """После сетевого await старая выборка уже не даёт права на отправку."""
        return (
            poll["cycle_date"] == self.cycle_date_str()
            and self.repo.conn.execute(
                "SELECT 1 FROM yougile_polls p JOIN yougile_cycles c"
                " ON c.cycle_date=p.cycle_date AND c.plan_version=p.version"
                " WHERE p.cycle_date=? AND p.version=? AND p.tg_user_id=? AND p.items_json=?"
                " AND c.plan_checksum IS ? AND c.plan_json=?",
                (
                    poll["cycle_date"],
                    poll["version"],
                    poll["tg_user_id"],
                    poll["items_json"],
                    cycle["plan_checksum"],
                    cycle["plan_json"],
                ),
            ).fetchone()
            is not None
        )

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
            ui = self._ui()
            tasks = self._ui_tasks(recipients[tid])
            answers = self._ui_answers(tid, active_version)
            view = ui.initial_view(tasks, answers)
            screen = self._ui_screen_for_state(
                tid,
                active_version,
                {
                    "kind": view.kind,
                    "index": view.index or 0,
                    "revision": view.revision,
                    "comment_focus": None,
                },
                tasks,
                answers,
                now=now,
                plan_present=True,
                delivery_state=None,
            )
            text, kb = screen.text, screen.reply_markup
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
                msg = await self.api.send_message(
                    tid,
                    text,
                    reply_markup=kb,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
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
            with self.repo.tx() as c:
                c.execute(
                    "UPDATE yougile_polls SET view_kind=?, focus_idx=?, edit_revision=0,"
                    " comment_focus=NULL, active_message_id=message_id, updated_at=?"
                    " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                    (
                        view.kind,
                        int(view.index or 0),
                        _py_iso(now),
                        self.cycle_date_str(),
                        tid,
                        active_version,
                    ),
                )
            new_mid = int(msg["message_id"])
            from .ui_owner import claim as _claim_ui
            from .ui_owner import known_message_ids
            from .ui_owner import retire as _retire_ui

            old_ids = [
                m for m in known_message_ids(self.repo, tid, exclude=new_mid) if m != new_mid
            ]
            _claim_ui(self.repo, tid, new_mid, "yougile:screen")
            if old_ids:
                await _retire_ui(self.api, int(tid), old_ids, current=new_mid)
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
            ui = self._ui()
            tasks = self._ui_tasks(items)
            answers_ui = self._ui_answers(tid, int(poll["version"]))
            if not ui.should_remind(
                tasks,
                answers_ui,
                delivered=True,
                admitted=True,
                dm_ok=self._ui_is_dm_ok(tid),
                window_open=now < self.bounds["deadline"],
            ):
                continue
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
            pending = len([t for t in tasks if not answers_ui.get(t.uuid, ui.Answer()).answered])
            tag = self._ui_tag()
            ver = int(poll["version"])
            kb = {
                "inline_keyboard": [
                    [ui.button("Продолжить опрос", ui.callback("r", tag, 0, ver))],
                    [ui.button(f"Мои поручения · {len(tasks)}", ui.callback("l", tag, 0, ver))],
                ]
            }
            text = (
                "Напоминание\n\n"
                f"Осталось ответить: {pending} из {len(tasks)}\n"
                "До собрания: вторник, 21:30"
            )
            now = self._fresh_now(now)
            if now >= self.bounds["deadline"]:
                self._finish_action(akey, now, state="not_delivered", error="deadline_before_send")
                continue
            if not self._poll_is_current(poll, cycle):
                self._finish_action(akey, now, state="prepared", error="poll_changed")
                break
            try:
                msg = await self.api.send_message(
                    tid,
                    text,
                    reply_markup=kb,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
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
            rem_mid = int(msg["message_id"])
            from .ui_owner import claim as _claim_ui
            from .ui_owner import known_message_ids
            from .ui_owner import retire as _retire_ui

            rem_old = [
                m for m in known_message_ids(self.repo, tid, exclude=rem_mid) if m != rem_mid
            ]
            _claim_ui(self.repo, tid, rem_mid, "yougile:screen")
            self.repo.conn.execute(
                "UPDATE yougile_polls SET active_message_id=?, updated_at=?"
                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                (rem_mid, _py_iso(now), self.cycle_date_str(), tid, int(poll["version"])),
            )
            self.repo.conn.commit()
            if rem_old:
                await _retire_ui(self.api, int(tid), rem_old, current=rem_mid)

    # ==== входящие ответы ====
    def is_own_callback(self, data: str) -> bool:
        return isinstance(data, str) and (data.startswith("yg:") or data.startswith("wy:"))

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
            if kind == "n" or kind in {"c", "o", "m", "l", "h", "r", "x"}:
                if len(parts) != 5:
                    return None
                idx = int(parts[3])
                ver = int(parts[4])
                if idx < 0 or ver <= 0:
                    return None
                return (kind, idx, ver, None)
        except ValueError:
            return None
        return None

    async def _ui_refresh_clicked(
        self, user_id: int, ver: int, now: datetime, message_id: int
    ) -> bool:
        """Сериализованный edit с проверяемой сходимостью к последнему состоянию.

        Состояние (фокус/вид/контекст) пишется без удержания сетевой блокировки,
        поэтому более новый callback успевает записать его во время медленного
        edit. Владелец lock после каждого await перечитывает состояние и
        повторяет edit, пока экран не сойдётся с актуальным; при финальном
        отказе Telegram создаётся ровно один заменяющий экран, а сохранённый
        ответ/комментарий не отменяется.
        """
        lock = self._ui_lock(user_id, ver)
        if lock.locked():
            # Текущий редактор сам дочитает новое состояние; оставляем
            # долговечный маркер на случай его отмены/сбоя.
            self.repo.conn.execute(
                "UPDATE yougile_polls SET refresh_pending=1, updated_at=?"
                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                (_py_iso(now), self.cycle_date_str(), int(user_id), int(ver)),
            )
            self.repo.conn.execute(
                "UPDATE yougile_ui_screens SET refresh_pending=1, updated_at=?"
                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                (_py_iso(now), self.cycle_date_str(), int(user_id), int(ver)),
            )
            self.repo.conn.commit()
            return True
        async with lock:
            last_status: int | None = None
            last_desc = ""
            for _attempt in range(5):
                cycle = self._cycle_row()
                if cycle is None or int(cycle["plan_version"] or 0) != int(ver):
                    return False
                plan, _pver, items, delivery, _err = self._ui_plan_for(user_id)
                tasks = self._ui_tasks(items)
                answers = self._ui_answers(user_id, ver)
                state = self._ui_state(user_id, ver)
                generation = (
                    state.get("kind") or "menu",
                    int(state.get("index") or 0),
                    bool(state.get("revision")),
                    state.get("comment_focus"),
                    state.get("ctx"),
                    int(message_id),
                )
                screen = self._ui_screen_for_state(
                    user_id,
                    ver,
                    state,
                    tasks,
                    answers,
                    now=now,
                    plan_present=plan is not None,
                    delivery_state=delivery,
                )
                failed = False
                try:
                    await self.api.edit_message_text(
                        user_id,
                        int(message_id),
                        screen.text,
                        screen.reply_markup,
                        parse_mode=screen.parse_mode,
                        disable_web_page_preview=True,
                    )
                except asyncio.CancelledError:
                    post = self._ui_state(user_id, ver)
                    if (
                        (post.get("kind") or "menu"),
                        int(post.get("index") or 0),
                        bool(post.get("revision")),
                        post.get("comment_focus"),
                        post.get("ctx"),
                    ) != (
                        (state.get("kind") or "menu"),
                        int(state.get("index") or 0),
                        bool(state.get("revision")),
                        state.get("comment_focus"),
                        state.get("ctx"),
                    ):
                        # Новый экран уже записан и ждал владельца lock:
                        # перед отменой рисуем последнее состояние.
                        try:
                            latest = self._ui_screen_for_state(
                                user_id,
                                ver,
                                post,
                                self._ui_tasks(items),
                                self._ui_answers(user_id, ver),
                                now=now,
                                plan_present=plan is not None,
                                delivery_state=delivery,
                            )
                            await self.api.edit_message_text(
                                user_id,
                                int(message_id),
                                latest.text,
                                latest.reply_markup,
                                parse_mode=latest.parse_mode,
                                disable_web_page_preview=True,
                            )
                            self._ui_set_state(
                                user_id,
                                ver,
                                kind=post.get("kind") or "menu",
                                index=int(post.get("index") or 0),
                                revision=bool(post.get("revision")),
                                comment_focus=post.get("comment_focus"),
                                message_id=int(message_id),
                                now=now,
                            )
                            self.repo.conn.execute(
                                "UPDATE yougile_polls SET refresh_pending=0"
                                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                                (self.cycle_date_str(), int(user_id), int(ver)),
                            )
                            self.repo.conn.execute(
                                "UPDATE yougile_ui_screens SET refresh_pending=0"
                                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                                (self.cycle_date_str(), int(user_id), int(ver)),
                            )
                            self.repo.conn.commit()
                        except BaseException:
                            pass
                    raise
                except Exception as exc:  # noqa: BLE001
                    desc = str(getattr(exc, "description", "") or exc).lower()
                    failed = "not modified" not in desc
                    last_status = int(getattr(exc, "status", 0) or 0)
                    last_desc = desc
                    if failed:
                        log.info("yougile ui edit failed: %s", type(exc).__name__)
                post = self._ui_state(user_id, ver)
                post_gen = (
                    post.get("kind") or "menu",
                    int(post.get("index") or 0),
                    bool(post.get("revision")),
                    post.get("comment_focus"),
                    post.get("ctx"),
                    int(message_id),
                )
                if post_gen != generation:
                    continue  # экран ушёл вперёд — рисуем актуальное состояние
                if not failed:
                    self._ui_set_state(
                        user_id,
                        ver,
                        kind=post.get("kind") or "menu",
                        index=int(post.get("index") or 0),
                        revision=bool(post.get("revision")),
                        comment_focus=post.get("comment_focus"),
                        message_id=int(message_id),
                        now=now,
                    )
                    self.repo.conn.execute(
                        "UPDATE yougile_polls SET refresh_pending=0"
                        " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                        (self.cycle_date_str(), int(user_id), int(ver)),
                    )
                    self.repo.conn.execute(
                        "UPDATE yougile_ui_screens SET refresh_pending=0"
                        " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                        (self.cycle_date_str(), int(user_id), int(ver)),
                    )
                    self.repo.conn.commit()
                    return True
                break
            # Окончательный отказ edit: заменяющий экран создаём только для
            # доказанно окончательного 400. При неоднозначном таймауте/5xx/429
            # оставляем старый экран и помечаем refresh_pending для повтора.
            if not (
                last_status == 400 and ("not found" in last_desc or "message to edit" in last_desc)
            ):
                self.repo.conn.execute(
                    "UPDATE yougile_polls SET refresh_pending=1"
                    " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                    (self.cycle_date_str(), int(user_id), int(ver)),
                )
                self.repo.conn.execute(
                    "UPDATE yougile_ui_screens SET refresh_pending=1"
                    " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                    (self.cycle_date_str(), int(user_id), int(ver)),
                )
                self.repo.conn.commit()
                return False
            try:
                screen = self._ui_screen_for_state(
                    user_id,
                    ver,
                    self._ui_state(user_id, ver),
                    self._ui_tasks(items),
                    self._ui_answers(user_id, ver),
                    now=now,
                    plan_present=plan is not None,
                    delivery_state=delivery,
                )
                msg = await self.api.send_message(
                    user_id,
                    screen.text,
                    screen.reply_markup,
                    parse_mode=screen.parse_mode,
                    disable_web_page_preview=True,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("yougile ui replacement failed: %s", type(exc).__name__)
                return False
            new_mid = int(msg["message_id"])
            cur = self._ui_state(user_id, ver)
            self._ui_set_state(
                user_id,
                ver,
                kind=cur.get("kind") or "menu",
                index=int(cur.get("index") or 0),
                revision=bool(cur.get("revision")),
                comment_focus=cur.get("comment_focus"),
                message_id=new_mid,
                now=now,
            )
            self.repo.conn.execute(
                "UPDATE yougile_polls SET refresh_pending=0"
                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                (self.cycle_date_str(), int(user_id), int(ver)),
            )
            self.repo.conn.execute(
                "UPDATE yougile_ui_screens SET refresh_pending=0"
                " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                (self.cycle_date_str(), int(user_id), int(ver)),
            )
            self.repo.conn.commit()
            self.repo.log(
                "yougile_ui_replaced",
                f"cycle={self.cycle_date_str()} user={user_id} version={ver} msg={new_mid}",
            )
            return True

    def _ui_owns_message(self, user_id: int, ver: int, message_id: int | None) -> bool:
        if message_id is None:
            return False
        own = self.repo.get_ui_owner(user_id)
        if own and own.get("message_id"):
            return int(own["message_id"]) == int(message_id)
        poll = self._ui_poll_row(user_id, ver)
        if poll is not None:
            # До появления канонического владельца — совместимый bootstrap по
            # известному активному экрану опроса.
            active = poll["active_message_id"] or poll["message_id"]
            if active is not None and int(message_id) == int(active):
                return True
        row = self._ui_screen_row(user_id, ver)
        if (
            row is not None
            and row["message_id"] is not None
            and int(message_id) == int(row["message_id"])
        ):
            return True
        # Напоминание — отдельный экран с теми же действиями; его кнопки
        # принимаются, пока действие живо в ledger текущей версии.
        rem = self.repo.conn.execute(
            "SELECT 1 FROM yougile_delivery WHERE cycle_date=? AND tg_user_id=?"
            " AND kind='reminder' AND state='delivered' AND message_id=? AND ("
            " action_key=? OR action_key LIKE ?)",
            (
                self.cycle_date_str(),
                int(user_id),
                int(message_id),
                self._poll_action_key("reminder", int(user_id), ver),
                f"%:reminder:{int(user_id)}:v{int(ver)}",
            ),
        ).fetchone()
        return rem is not None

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
        if isinstance(data, str) and data.startswith("wy:"):
            from . import yougile_whois

            if self.mode in ("legacy", "shadow"):
                await self._answer(cq_id, "Кнопка недоступна")
                return
            await yougile_whois.handle_callback(
                self, cq_id, user_id, chat_id, message_id, data, now
            )
            return
        if (
            isinstance(data, str)
            and data.startswith("yg:")
            and user_id is not None
            and message_id is not None
            and self._cycle_row() is not None
        ):
            from . import yougile_whois

            if yougile_whois.active_for_message(
                self.repo, self.cycle_date_str(), int(user_id), int(message_id)
            ):
                await self._answer(cq_id, "Сейчас открыт вопрос о имени")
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
        if not self._may_send(int(user_id)):
            await self._answer(cq_id, "Нет доступа")
            return
        # Справка не зависит от плана/версии цикла: отдельная кнопка должна
        # работать без замороженного плана, а старая help-кнопка — вести в
        # актуальную справку (включая вход в админку), не воскрешая опрос.
        if kind == "h":
            if not self._ui_owns_message(int(user_id), ver, message_id):
                await self._answer(cq_id, "Сообщение устарело. Открой /start.")
                return
            ok = await self.show_start(
                int(user_id),
                now,
                update_id=update_id,
                view_kind="help",
                message_id=int(message_id) if message_id is not None else None,
            )
            await self._answer(cq_id, None if ok else "Не удалось открыть справку")
            return
        cycle_row = self._cycle_row()
        if cycle_row is None or int(cycle_row["plan_version"] or 0) != int(ver):
            await self._answer(cq_id, "Опрос устарел. Открой /start.")
            return
        plan, _pver, plan_items, _delivery, _err = self._ui_plan_for(int(user_id))
        poll = self._ui_poll_row(int(user_id), ver)
        ui_state = self._ui_state(int(user_id), ver)
        if plan is None:
            await self._answer(cq_id, "План опроса ещё не сформирован")
            return
        items = plan_items
        if poll is None and not plan_items and kind not in {"m", "l", "h", "r", "n"}:
            # пользователь без назначений: допустимы только меню/список/помощь
            await self._answer(cq_id, "Поручение не найдено")
            return
        if not self._ui_owns_message(int(user_id), ver, message_id):
            await self._answer(cq_id, "Сообщение устарело. Открой /start.")
            return
        task_kinds = {"s", "c", "o"}
        if kind in task_kinds and not (0 <= idx < len(items)):
            await self._answer(cq_id, "Неизвестная кнопка")
            return
        state = ui_state
        cur_ctx = state.get("ctx")
        new_ctx = self._ctx_next(cur_ctx, update_id)
        # Порядок update_id: навигация и вооружение комментария не могут
        # откатить более новый экран/фокус. Статус при уже снятом фокусе
        # проверяется отдельно по собственному status_update_id (старый
        # статус не должен блокироваться более новым комментарием).
        stale_order = (
            update_id is not None and cur_ctx is not None and int(update_id) < int(cur_ctx)
        )
        if stale_order and (kind == "s" and state.get("comment_focus") is None) is False:
            await self._answer(cq_id, "Устарело")
            pp = self._ui_poll_row(int(user_id), int(ver))
            if pp is not None and pp["refresh_pending"] and now < self.bounds["deadline"]:
                await self._ui_refresh_clicked(int(user_id), ver, now, int(message_id))
            return
        if kind == "n":
            # Прежняя навигация больше не существует: только фиксируем
            # контекст (поздний callback не откатит новый экран) и показываем
            # актуальный экран без изменения ответа/комментария. После
            # дедлайна экран не редактируем — только безопасный ответ.
            self._ui_set_state(
                int(user_id),
                ver,
                kind=state.get("kind") or "menu",
                index=int(state.get("index") or 0),
                revision=bool(state.get("revision")),
                comment_focus=None,
                ctx=new_ctx,
                message_id=int(message_id),
                now=now,
            )
            await self._answer(cq_id, "Кнопка устарела. Открой /start.")
            if now < self.bounds["deadline"]:
                await self._ui_refresh_clicked(int(user_id), ver, now, int(message_id))
            return
        if kind in {"m", "l", "h", "r"}:
            if kind == "m":
                nkind, nidx, nrev = "menu", 0, False
            elif kind == "l":
                nkind, nidx, nrev = "list", 0, False
            elif kind == "h":
                nkind, nidx, nrev = "help", 0, False
            else:
                if now >= self.bounds["deadline"] or not items:
                    nkind, nidx, nrev = "menu", 0, False
                else:
                    ui = self._ui()
                    view = ui.initial_view(
                        self._ui_tasks(items), self._ui_answers(int(user_id), ver)
                    )
                    nkind, nidx, nrev = view.kind, int(view.index or 0), view.revision
            self._ui_set_state(
                int(user_id),
                ver,
                kind=nkind,
                index=nidx,
                revision=nrev,
                comment_focus=None,
                ctx=new_ctx,
                message_id=int(message_id),
                now=now,
            )
            await self._answer(cq_id, None)
            await self._ui_refresh_clicked(int(user_id), ver, now, int(message_id))
            return
        if kind == "o":
            self._ui_set_state(
                int(user_id),
                ver,
                kind="task",
                index=idx,
                revision=True,
                comment_focus=None,
                ctx=new_ctx,
                message_id=int(message_id),
                now=now,
            )
            await self._answer(cq_id, None)
            await self._ui_refresh_clicked(int(user_id), ver, now, int(message_id))
            return
        if kind == "x":
            back_idx = state.get("comment_focus")
            if back_idx is None:
                back_idx = state.get("index") if state.get("kind") == "task" else 0
            self._ui_set_state(
                int(user_id),
                ver,
                kind="task",
                index=int(back_idx or 0),
                revision=bool(state.get("revision")),
                comment_focus=None,
                ctx=new_ctx,
                message_id=int(message_id),
                now=now,
            )
            await self._answer(cq_id, None)
            await self._ui_refresh_clicked(int(user_id), ver, now, int(message_id))
            return
        if kind == "c":
            if now >= self.bounds["deadline"]:
                await self._answer(cq_id, "Срок ответа истёк")
                return
            self._ui_set_state(
                int(user_id),
                ver,
                kind="comment",
                index=idx,
                revision=bool(state.get("revision")),
                comment_focus=idx,
                ctx=new_ctx,
                message_id=int(message_id),
                now=now,
            )
            await self._answer(cq_id, "Пришли комментарий одним сообщением.")
            await self._ui_refresh_clicked(int(user_id), ver, now, int(message_id))
            return
        # kind == "s": статус разрешён строго до дедлайна
        if now >= self.bounds["deadline"]:
            await self._answer(cq_id, "Срок ответа истёк")
            return
        status = CB_STATUS[code]
        task_uuid = items[idx]["task_uuid"]
        outcome = ""
        with self.repo.tx() as c:
            existing = c.execute(
                "SELECT status, status_update_id, comment_update_id, source_update_id,"
                " status_updated_at, updated_at, answered_at, comment FROM yougile_answers"
                " WHERE cycle_date=? AND plan_version=? AND task_uuid=? AND tg_user_id=?",
                (self.cycle_date_str(), ver, task_uuid, user_id),
            ).fetchone()
            if self._event_stale(update_id, existing, "status_update_id", now):
                outcome = "stale"
            else:
                draft = c.execute(
                    "SELECT comment, comment_update_id FROM yougile_task_comments"
                    " WHERE cycle_date=? AND plan_version=? AND task_uuid=? AND tg_user_id=?",
                    (self.cycle_date_str(), ver, task_uuid, user_id),
                ).fetchone()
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
                    outcome = "same"
                else:
                    comment = existing["comment"] if existing is not None else None
                    comment_uid = existing["comment_update_id"] if existing is not None else None
                    if (not comment) and draft is not None:
                        comment = draft["comment"]
                        comment_uid = draft["comment_update_id"]
                    c.execute(
                        "INSERT INTO yougile_answers(cycle_date, plan_version, task_uuid,"
                        " tg_user_id, status, comment, comment_update_id, answered_at,"
                        " updated_at, status_update_id, status_updated_at)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?)"
                        " ON CONFLICT(cycle_date, plan_version, task_uuid, tg_user_id)"
                        " DO UPDATE SET status=excluded.status,"
                        " updated_at=excluded.updated_at,"
                        " status_update_id=COALESCE(excluded.status_update_id,"
                        " yougile_answers.status_update_id),"
                        " status_updated_at=excluded.status_updated_at,"
                        " comment=COALESCE(yougile_answers.comment, excluded.comment),"
                        " comment_update_id=COALESCE(yougile_answers.comment_update_id,"
                        " excluded.comment_update_id),"
                        " source_update_id=NULL",
                        (
                            self.cycle_date_str(),
                            ver,
                            task_uuid,
                            int(user_id),
                            status,
                            comment,
                            comment_uid,
                            _py_iso(now),
                            _py_iso(now),
                            int(update_id) if update_id is not None else None,
                            _py_iso(now),
                        ),
                    )
                    c.execute(
                        "DELETE FROM yougile_task_comments WHERE cycle_date=?"
                        " AND plan_version=? AND task_uuid=? AND tg_user_id=?",
                        (self.cycle_date_str(), ver, task_uuid, int(user_id)),
                    )
                    outcome = "applied"
        if outcome == "stale":
            await self._answer(cq_id, "Устарело")
            return  # поздний повтор не перетирает более новый ответ
        ui = self._ui()
        tasks = self._ui_tasks(items)
        answers = self._ui_answers(int(user_id), ver)
        current = ui.View("task", idx, bool(state.get("revision")))
        nview = ui.after_status_saved(tasks, answers, current)
        self._ui_set_state(
            int(user_id),
            ver,
            kind=nview.kind,
            index=int(nview.index or 0),
            revision=nview.revision,
            comment_focus=None,
            ctx=new_ctx,
            message_id=int(message_id),
            now=now,
        )
        if outcome == "same":
            await self._answer(cq_id, "Уже отмечено")
        else:
            self.repo.log(
                "yougile_answer",
                f"cycle={self.cycle_date_str()} task_index={idx} status={status}",
            )
            await self._answer(cq_id, STATUS_LABELS[status])
        await self._ui_refresh_clicked(int(user_id), ver, now, int(message_id))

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
        self,
        user_id: int,
        ver: int,
        now: datetime,
        expected_context: int | None = None,
        *,
        exact: bool = False,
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

    def _clear_if_context_unchanged(self, user_id: int, ver: int, now: datetime, ctx: Any) -> None:
        """Снять фокус только если более новый контекст не появился во время await."""
        self._force_clear_comment_focus(user_id, ver, now, ctx, exact=True)

    async def _ui_abort(
        self,
        user_id: int,
        ver: int,
        idx: int,
        now: datetime,
        message_id: int | None,
        update_id: int | None,
        reason: str,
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
        self,
        lock: asyncio.Lock,
        user_id: int,
        ver: int,
        idx: int,
        now: datetime,
        message_id: int | None,
        update_id: int | None,
    ) -> bool:
        async with lock:
            for _attempt in range(4):
                poll = self.repo.conn.execute(
                    "SELECT * FROM yougile_polls WHERE cycle_date=? AND tg_user_id=? AND version=?",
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
                    json.loads(poll["items_json"]),
                    int(poll["focus_idx"]),
                    self._answers_for(user_id, ver),
                    ver,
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
            user_id,
            ver,
            idx,
            now,
            message_id,
            update_id,
            reason,
            current["comment_context_update_id"],
        )

    async def _answer(self, cq_id: str | None, text: str | None) -> None:
        if not cq_id:
            return
        try:
            await self.api.answer_callback_query(cq_id, text)
        except Exception as exc:  # noqa: BLE001
            log.info("yougile callback answer failed: %s", type(exc).__name__)

    def reset_focus(
        self,
        user_id: int,
        ver: int | None = None,
        update_id: int | None = None,
        *,
        focus_idx: int | None = None,
        event_at: datetime | None = None,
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
            if row is not None:
                cur_ctx = row["comment_context_update_id"]
                if not self._ctx_stale(cur_ctx, update_id):
                    c.execute(
                        "UPDATE yougile_polls SET comment_focus=NULL,"
                        " focus_idx=COALESCE(?,focus_idx),"
                        " refresh_pending=CASE WHEN ? IS NULL THEN refresh_pending ELSE 1 END,"
                        " comment_context_update_id=?, updated_at=?"
                        " WHERE cycle_date=? AND tg_user_id=? AND version=?",
                        (
                            focus_idx,
                            focus_idx,
                            self._ctx_next(cur_ctx, update_id),
                            _py_iso(self.clock.now()),
                            self.cycle_date_str(),
                            int(user_id),
                            int(ver),
                        ),
                    )
        # Фокус мог быть открыт и в экране без доставленного опроса.
        with self.repo.tx() as c:
            c.execute(
                "UPDATE yougile_ui_screens SET comment_focus=NULL,"
                " comment_context_update_id=COALESCE(?, comment_context_update_id),"
                " updated_at=? WHERE cycle_date=? AND tg_user_id=? AND version=?"
                " AND comment_focus IS NOT NULL",
                (
                    int(update_id) if update_id is not None else None,
                    _py_iso(self.clock.now()),
                    self.cycle_date_str(),
                    int(user_id),
                    int(ver),
                ),
            )

    def _participating_poll(
        self,
        user_id: int,
        received: datetime | None = None,
        *,
        callback_update_id: int | None = None,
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
            elif (
                start
                and attempt
                and attempt <= received < start
                and _is_plain_int(callback_update_id)
            ):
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
        kind = parsed[0]
        try:
            n_items = len(json.loads(poll["items_json"]))
        except (TypeError, ValueError, KeyError):
            return False
        index_ok = kind in {"m", "l", "h", "r", "n", "x"} or (0 <= parsed[1] < n_items)
        owned = _is_plain_int(msg.get("message_id")) and (
            poll["state"] == "sending"
            or msg["message_id"]
            in {x for x in (poll["message_id"], poll["active_message_id"]) if x is not None}
        )
        if not owned and _is_plain_int(msg.get("message_id")):
            rem = self.repo.conn.execute(
                "SELECT 1 FROM yougile_delivery WHERE cycle_date=? AND tg_user_id=?"
                " AND kind='reminder' AND state='delivered' AND message_id=? AND"
                " action_key=?",
                (
                    poll["cycle_date"],
                    poll["tg_user_id"],
                    msg["message_id"],
                    self._poll_action_key(
                        "reminder", int(poll["tg_user_id"]), int(poll["version"])
                    ),
                ),
            ).fetchone()
            owned = rem is not None
        return (
            sender.get("id") == poll["tg_user_id"]
            and not sender.get("is_bot")
            and isinstance(chat, dict)
            and chat.get("type") == "private"
            and chat.get("id") == poll["tg_user_id"]
            and owned
            and parsed[2] == poll["version"]
            and index_ok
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
            poll
            and parse_iso(poll["send_started_at"]) <= received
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
                poll is not None
                and poll["state"] == "delivered"
                and self._callback_matches_poll(cq, poll)
                and self._may_send(sender["id"])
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
        """Текст — только комментарий в явно открытом фокусе 0.2.1."""
        now = now or self.clock.now()
        if (
            user_id is None
            or chat_id != user_id
            or not text.strip()
            or text.lstrip().startswith("/")
        ):
            return False
        if update_id is not None:
            # Принадлежность уже принятого текста переживает смену версии,
            # цикла и последующие правки ответа.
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
        local = now.astimezone(MSK)
        if not (self.bounds["day_start"] <= local <= self.bounds["protocol_retry_until"]):
            return False  # старый/чужой апдейт не меняет текущий цикл
        cycle = self._cycle_row()
        if cycle is None or (cycle["plan_json"] or "").strip() == "":
            return False
        ver = int(cycle["plan_version"] or 1)
        # Незавершённый ввод прежнего UI (имя, админ) не перехватываем.
        legacy_state = self.repo.get_ui_state(int(user_id)).get("screen") or {}
        ls = legacy_state.get("s")
        if ls in ("cm", "cmst", "name", "enme", "add_member", "wusr"):
            return False
        state = self._ui_state(int(user_id), ver)
        focus = state.get("comment_focus")
        if focus is None:
            from . import yougile_whois

            if await yougile_whois.handle_text_input(self, int(user_id), text, now):
                return True
        if focus is None:
            # Обычный текст без фокуса не ответ и не комментарий. Двигаем
            # только барьер контекста, чтобы восстановленный поздний callback
            # «комментарий» не вооружился задним числом; текст не сохраняем
            # и не перехватываем у прежнего controller.
            if update_id is not None:
                nxt = self._ctx_next(state.get("ctx"), update_id)
                self._ui_set_state(
                    int(user_id),
                    ver,
                    kind=state.get("kind") or "menu",
                    index=int(state.get("index") or 0),
                    revision=bool(state.get("revision")),
                    comment_focus=None,
                    ctx=nxt,
                    now=now,
                )
            return False
        if now >= self.bounds["deadline"] or now < self.bounds["survey"]:
            self._ui_set_state(
                int(user_id),
                ver,
                kind="task",
                index=int(focus),
                revision=bool(state.get("revision")),
                comment_focus=None,
                ctx=self._ctx_next(state.get("ctx"), update_id),
                now=now,
            )
            return True
        if not self._may_send(int(user_id)):
            self._ui_set_state(
                int(user_id),
                ver,
                kind="task",
                index=int(focus),
                revision=bool(state.get("revision")),
                comment_focus=None,
                ctx=self._ctx_next(state.get("ctx"), update_id),
                now=now,
            )
            return True
        plan, _ver, items, _delivery, _err = self._ui_plan_for(int(user_id))
        if plan is None:
            return True
        idx = int(focus)
        if idx < 0 or idx >= len(items):
            self._ui_set_state(
                int(user_id),
                ver,
                kind="menu",
                index=0,
                revision=False,
                comment_focus=None,
                ctx=self._ctx_next(state.get("ctx"), update_id),
                now=now,
            )
            return True
        if self._ctx_stale(state.get("ctx"), update_id):
            return True  # восстановленный старый текст не привязывается к новому выбору
        task_uuid = items[idx]["task_uuid"]
        comment = text  # дословно, без LLM и нормализации
        outcome = ""
        with self.repo.tx() as c:
            p2 = c.execute(
                "SELECT comment_focus, comment_context_update_id, edit_revision"
                " FROM yougile_polls WHERE cycle_date=? AND tg_user_id=? AND version=?",
                (self.cycle_date_str(), int(user_id), ver),
            ).fetchone()
            cur_ctx = p2["comment_context_update_id"] if p2 else state.get("ctx")
            ans = c.execute(
                "SELECT comment_update_id, updated_at, answered_at FROM yougile_answers"
                " WHERE cycle_date=? AND plan_version=? AND task_uuid=? AND tg_user_id=?",
                (self.cycle_date_str(), ver, task_uuid, int(user_id)),
            ).fetchone()
            draft = c.execute(
                "SELECT comment_update_id, updated_at FROM yougile_task_comments"
                " WHERE cycle_date=? AND plan_version=? AND task_uuid=? AND tg_user_id=?",
                (self.cycle_date_str(), ver, task_uuid, int(user_id)),
            ).fetchone()
            existing_row = ans if ans is not None else draft
            poll_focus = None if p2 is None else p2["comment_focus"]
            if (
                p2 is not None and (poll_focus is None or int(poll_focus) != idx)
            ) or self._ctx_stale(cur_ctx, update_id):
                outcome = "drop"
            elif existing_row is not None and self._event_stale(
                update_id, existing_row, "comment_update_id", now
            ):
                outcome = "stale"
            else:
                if ans is not None:
                    c.execute(
                        "UPDATE yougile_answers SET comment=COALESCE(?, comment), updated_at=?,"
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
                        "DELETE FROM yougile_task_comments WHERE cycle_date=?"
                        " AND plan_version=? AND task_uuid=? AND tg_user_id=?",
                        (self.cycle_date_str(), ver, task_uuid, int(user_id)),
                    )
                else:
                    c.execute(
                        "INSERT INTO yougile_task_comments(cycle_date, plan_version,"
                        " task_uuid, tg_user_id, comment, comment_update_id, updated_at)"
                        " VALUES(?,?,?,?,?,?,?)"
                        " ON CONFLICT(cycle_date, plan_version, task_uuid, tg_user_id)"
                        " DO UPDATE SET comment=excluded.comment,"
                        " comment_update_id=COALESCE(excluded.comment_update_id,"
                        " yougile_task_comments.comment_update_id),"
                        " updated_at=excluded.updated_at",
                        (
                            self.cycle_date_str(),
                            ver,
                            task_uuid,
                            int(user_id),
                            comment,
                            int(update_id) if update_id is not None else None,
                            _py_iso(now),
                        ),
                    )
                c.execute(
                    "INSERT OR IGNORE INTO yougile_text_updates"
                    "(cycle_date, plan_version, tg_user_id, update_id, task_uuid, created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (
                        self.cycle_date_str(),
                        ver,
                        int(user_id),
                        int(update_id) if update_id is not None else -1,
                        task_uuid,
                        _py_iso(now),
                    ),
                )
                outcome = "ok"
        if outcome in ("drop", "stale"):
            return True  # не передаём старый текст в legacy-меню
        self._ui_set_state(
            int(user_id),
            ver,
            kind="task",
            index=idx,
            revision=bool(state.get("revision")),
            comment_focus=None,
            ctx=self._ctx_next(state.get("ctx"), update_id),
            message_id=state.get("message_id"),
            now=now,
        )
        if self.mode == "pilot" and state.get("message_id"):
            await self._ui_refresh_clicked(int(user_id), ver, now, int(state["message_id"]))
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
            "SELECT tg_user_id, state FROM yougile_polls WHERE cycle_date=? AND version=?",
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

    def _pair_delivery_states(self, version: int, plan_payload: dict) -> dict[tuple[int, str], str]:
        """Per-pair delivery proof for the active plan version.

        A reconciled version copies the old poll's delivered flag before its
        survey_update succeeds.  Pairs newly added to that version are only
        delivered when the version's survey_update (or its initial survey for
        a new recipient) is actually delivered; older pairs remain delivered
        from the earlier delivered version.
        """
        ver = int(version)
        polls = self.repo.conn.execute(
            "SELECT tg_user_id, version, state, items_json FROM yougile_polls"
            " WHERE cycle_date=? ORDER BY version",
            (self.cycle_date_str(),),
        ).fetchall()
        update_states: dict[tuple[int, int], str] = {}
        for r in self.repo.conn.execute(
            "SELECT tg_user_id, action_key, state FROM yougile_delivery"
            " WHERE cycle_date=? AND kind='survey_update'",
            (self.cycle_date_str(),),
        ).fetchall():
            update_states[
                (int(r["tg_user_id"]), _poll_version_from_action_key(str(r["action_key"])))
            ] = str(r["state"])
        survey_states: dict[tuple[int, int], str] = {}
        for r in self.repo.conn.execute(
            "SELECT tg_user_id, action_key, state FROM yougile_delivery"
            " WHERE cycle_date=? AND kind='survey' AND tg_user_id IS NOT NULL",
            (self.cycle_date_str(),),
        ).fetchall():
            survey_states[
                (int(r["tg_user_id"]), _poll_version_from_action_key(str(r["action_key"])))
            ] = str(r["state"])
        answered_pairs: set[tuple[int, str]] = set()
        for r in self.repo.conn.execute(
            "SELECT tg_user_id, task_uuid, status, comment FROM yougile_answers"
            " WHERE cycle_date=? AND plan_version=?",
            (self.cycle_date_str(), ver),
        ).fetchall():
            if str(r["status"] or "").strip() or str(r["comment"] or "").strip():
                answered_pairs.add((int(r["tg_user_id"]), str(r["task_uuid"])))
        for r in self.repo.conn.execute(
            "SELECT tg_user_id, task_uuid, comment FROM yougile_task_comments"
            " WHERE cycle_date=? AND plan_version=?",
            (self.cycle_date_str(), ver),
        ).fetchall():
            if str(r["comment"] or "").strip():
                answered_pairs.add((int(r["tg_user_id"]), str(r["task_uuid"])))
        delivered_pairs: set[tuple[int, str]] = set()
        active_poll: dict[int, str] = {}
        for r in polls:
            tid = int(r["tg_user_id"])
            v = int(r["version"])
            state = str(r["state"])
            if v == ver:
                active_poll[tid] = state
            if state != "delivered":
                continue
            try:
                items = json.loads(r["items_json"] or "[]")
            except (TypeError, ValueError, json.JSONDecodeError):
                items = []
            uuids = {
                str(x.get("task_uuid")) for x in items if isinstance(x, dict) and x.get("task_uuid")
            }
            upd = update_states.get((tid, v))
            # No survey_update row means an initial poll send for this
            # version; its survey ledger state (or the poll row when no ledger
            # row exists) proves the screen. When an update row exists, only
            # its delivered state proves the newly added pairs.
            if upd is None:
                proof_state = survey_states.get((tid, v), state)
                if proof_state == "delivered":
                    delivered_pairs |= {(tid, uuid) for uuid in uuids}
            elif upd == "delivered":
                delivered_pairs |= {(tid, uuid) for uuid in uuids}
        out: dict[tuple[int, str], str] = {}
        for rec in plan_payload.get("ready_recipients") or []:
            tid = int(rec["tg_user_id"])
            for item in rec.get("items") or []:
                uuid = str(item.get("task_uuid"))
                if (tid, uuid) in delivered_pairs:
                    out[(tid, uuid)] = "delivered"
                    continue
                # The updated screen may have been delivered later through
                # the UI even after survey_update got a definitive 403; a
                # recorded status/comment for this pair is that proof.  Never
                # override an ambiguous 5xx/timeout with an inherited old
                # poll flag: recorded answers there remain caveated facts.
                upd_early = update_states.get((tid, ver))
                surface_proof = (
                    upd_early
                    if upd_early is not None
                    else survey_states.get((tid, ver), active_poll.get(tid))
                )
                if (
                    (tid, uuid) in answered_pairs
                    and active_poll.get(tid) == "delivered"
                    and surface_proof in ("not_delivered", "failed")
                ):
                    out[(tid, uuid)] = "delivered"
                    continue
                upd = update_states.get((tid, ver))
                pstate = active_poll.get(tid, "prepared")
                pair_state = upd or survey_states.get((tid, ver), pstate)
                if pair_state in ("delivery_unknown", "sending"):
                    out[(tid, uuid)] = "delivery_unknown"
                elif pair_state in ("not_delivered", "failed"):
                    out[(tid, uuid)] = "not_delivered"
                else:
                    out[(tid, uuid)] = "prepared"
        return out

    def _build_summary(self, now: datetime, plan_payload: dict) -> dict:
        from .surveys.publication import build_snapshot

        ver = int(plan_payload.get("plan_version") or 1)
        answers = {
            (int(r["tg_user_id"]), str(r["task_uuid"])): dict(r)
            for r in self.repo.conn.execute(
                "SELECT * FROM yougile_answers WHERE cycle_date=? AND plan_version=?",
                (self.cycle_date_str(), ver),
            )
        }
        comments = {
            (int(r["tg_user_id"]), str(r["task_uuid"])): str(r["comment"] or "")
            for r in self.repo.conn.execute(
                "SELECT task_uuid, tg_user_id, comment FROM yougile_task_comments"
                " WHERE cycle_date=? AND plan_version=?",
                (self.cycle_date_str(), ver),
            )
        }
        return build_snapshot(
            plan_payload,
            self._delivery_states(ver),
            answers,
            comments,
            pair_deliveries=self._pair_delivery_states(ver, plan_payload),
            cycle_date=self.cycle_date_str(),
            frozen_at=_py_iso(now),
            frozen_at_msk=_msk_iso(now),
            team_base=getattr(self.config, "team_base", None),
        )

    @staticmethod
    def _render_summary(snapshot: dict) -> str:
        from .surveys.publication import render_summary_plain

        return render_summary_plain(snapshot)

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
        from .surveys.publication import render_summary_messages

        snapshot = self._build_summary(now, plan_payload)
        parts = render_summary_messages(snapshot)
        if len(parts) == 1:
            snapshot["rich_message"] = parts[0]
            rich_artifact = parts[0]
        else:
            # Preserve both the exact first payload and every part; delivery
            # reads the frozen list and never recomputes from current data.
            snapshot["rich_message"] = parts[0]
            snapshot["rich_messages"] = parts
            rich_artifact = {"parts": parts}
        _write_private(
            self._art_dir() / "summary.rich.json",
            json.dumps(rich_artifact, ensure_ascii=False, allow_nan=False),
        )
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
        from .publication_delivery import measure_message
        from .surveys.publication import render_summary_messages, render_summary_rich

        snapshot = json.loads(row["summary_snapshot"])
        parts = snapshot.get("rich_messages")
        if not isinstance(parts, list) or not parts:
            if snapshot.get("rich_message"):
                parts = [snapshot["rich_message"]]
            else:
                parts = (
                    render_summary_messages(snapshot)
                    if snapshot.get("rows")
                    else [render_summary_rich(snapshot)]
                )
        for part in parts:
            errors = measure_message(part)["errors"]
            if errors:
                # A frozen payload that cannot be sent is never silently
                # truncated: leave it in the ledger and record the refusal.
                flag = f"summary_rich_limit:{self.cycle_date_str()}"
                if self.repo.meta_get(flag) != "1":
                    self.repo.log("yougile_summary_rich_limit", f"cycle={self.cycle_date_str()}")
                    self.repo.meta_set(flag, "1")
                return
        multi = len(parts) > 1
        part_keys = [f"{akey}:part:{i + 1}:{len(parts)}" for i in range(len(parts))]
        # An old summary used the single base key. Never turn an already
        # delivered/ambiguous legacy ledger row into a new multipart resend;
        # a retryable legacy prepared/429 row may continue with base as part 1.
        legacy_row = self.repo.conn.execute(
            "SELECT state, not_before FROM yougile_delivery WHERE action_key=?", (akey,)
        ).fetchone()
        if legacy_row is not None:
            legacy_state = legacy_row["state"]
            if legacy_state in (
                "delivery_unknown",
                "sending",
                "not_delivered",
                "rich_rejected",
            ):
                return
            if legacy_state == "delivered":
                if not multi:
                    return
                existing_parts = self.repo.conn.execute(
                    "SELECT state FROM yougile_delivery WHERE action_key IN ("
                    + ",".join("?" for _ in part_keys)
                    + ")",
                    tuple(part_keys),
                ).fetchall()
                if not existing_parts:
                    return
                if all(r["state"] == "delivered" for r in existing_parts):
                    return
                keys = [akey, *part_keys[1:]]
            elif legacy_state in ("prepared", "retry"):
                keys = [akey, *part_keys[1:]] if multi else [akey]
            else:
                return
        else:
            keys = part_keys if multi else [akey]
        # Prepare every part once, so restart/retry can deliver only the
        # missing pieces and never resends a part with an unknown outcome.
        with self.repo.tx() as c:
            for key, part in zip(keys, parts, strict=True):
                digest = (
                    _sha256_text(json.dumps(part, ensure_ascii=False, sort_keys=True))
                    if multi
                    else _sha256_text(row["summary_snapshot"])
                )
                c.execute(
                    "INSERT OR IGNORE INTO yougile_delivery"
                    "(action_key, cycle_date, kind, state, payload_hash, created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (
                        key,
                        self.cycle_date_str(),
                        "summary",
                        "prepared",
                        digest,
                        _py_iso(now),
                        _py_iso(now),
                    ),
                )
        newly_delivered = False
        for key, part in zip(keys, parts, strict=True):
            lrow = self.repo.conn.execute(
                "SELECT state FROM yougile_delivery WHERE action_key=?", (key,)
            ).fetchone()
            state = lrow["state"] if lrow else "prepared"
            if state == "delivered":
                continue
            if state not in ("prepared", "retry"):
                return
            now = self._fresh_now(now)
            if now >= self.bounds["summary_until"]:
                return
            if not self._claim_action(key, now):
                return
            now = self._fresh_now(now)
            if now >= self.bounds["summary_until"]:
                self._finish_action(key, now, state="not_delivered", error="after_midnight")
                return
            try:
                msg = await self.api.send_rich_message(
                    int(chat_id), part, message_thread_id=thread_id
                )
            except asyncio.CancelledError:
                self._finish_action(
                    key, self._fresh_now(now), state="delivery_unknown", error="cancelled_in_send"
                )
                raise
            except Exception as exc:
                self._retry_or_fail(key, now, exc, self.bounds["summary_until"])
                return
            self._finish_action(key, now, state="delivered", message_id=int(msg["message_id"]))
            newly_delivered = True
        if newly_delivered:
            self.repo.log(
                "yougile_summary_delivered", f"cycle={self.cycle_date_str()} parts={len(parts)}"
            )

    # ==== протокол ====
    def _digest_llm_client(self) -> Any | None:
        """LLM-адаптер проекта для digest; при недоступности — None (fallback)."""
        override = getattr(self, "_digest_llm_override", None)
        if override is not None:
            from .meeting.digest import DigestLLMAdapter

            if callable(getattr(override, "complete_json", None)) or callable(override):
                return override
            return DigestLLMAdapter(override)
        if getattr(self, "_digest_llm_resolved", False):
            return getattr(self, "_digest_llm_value", None)
        llm: Any | None = None
        try:
            settings = getattr(self, "settings", None)
            mode = getattr(settings, "llm_mode", "mock")
            wants = getattr(settings, "llm_wants_real", None)
            if wants is None:
                wants = mode == "real" or (mode == "auto" and bool(getattr(settings, "llm_api_key", None)))
            if wants:
                from .app import create_llm

                raw = create_llm(settings)
                if callable(getattr(raw, "complete_json", None)):
                    llm = raw
                else:
                    from .meeting.digest import DigestLLMAdapter

                    llm = DigestLLMAdapter(raw)
        except Exception:  # noqa: BLE001 - LLM недоступен: детерминированный fallback
            llm = None
        self._digest_llm_resolved = True
        self._digest_llm_value = llm
        return llm

    async def _build_protocol_digests(
        self, doc: Any, now: datetime
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Digests по question_evidence с кэшем и детерминированным fallback."""
        from .meeting import digest as digest_mod
        from .meeting import rendering as r
        from .meeting import rich_protocol as rp

        questions = list(getattr(doc.meeting, "questions", None) or [])
        if not questions:
            return {}, {"enabled": False, "count": 0, "sources": {}, "diagnostics": []}
        settings = getattr(self, "settings", None)
        raw_timeout = getattr(settings, "llm_timeout", 20.0) if settings is not None else 20.0
        try:
            if raw_timeout is None:
                raw_timeout = 20.0
            timeout = max(0.0, min(float(raw_timeout), 15.0))
        except (TypeError, ValueError):
            timeout = 15.0
        cache_dir = getattr(self, "_digest_cache_dir", None) or getattr(
            settings, "digest_cache_dir", None
        )
        try:
            cache = digest_mod.DigestCache(cache_dir)
        except Exception:  # noqa: BLE001 - кэш не должен ломать протокол
            cache = digest_mod.DigestCache(memory_only=True)
        llm = self._digest_llm_client()

        async def one(question: Any) -> tuple[str, Any]:
            evidence = rp.question_evidence(question)
            title = r._card_label(question.card)
            result = await digest_mod.build_digest(
                evidence,
                title=title,
                llm=llm,
                cache=cache,
                timeout=timeout,
                max_chars=digest_mod.MAX_SUMMARY_CHARS,
            )
            return rp.question_digest_key(question), result

        results: list[Any] = []
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(one(q) for q in questions), return_exceptions=True),
                timeout=timeout + 2.0,
            )
        except Exception:  # noqa: BLE001 - общий таймаут: ниже детерминированный рендер
            results = []
        digests: dict[str, Any] = {}
        sources: dict[str, int] = {}
        diagnostics: list[str] = []
        for item in results:
            if isinstance(item, BaseException):
                diagnostics.append(type(item).__name__)
                continue
            key, result = item
            digests[key] = result.digest
            sources[result.source] = sources.get(result.source, 0) + 1
            if getattr(result, "diagnostic", None):
                diagnostics.append(str(result.diagnostic))
        meta = {
            "enabled": llm is not None,
            "count": len(digests),
            "sources": sources,
            "diagnostics": diagnostics[:20],
            "generated_at": _py_iso(now),
        }
        return digests, meta

    async def _build_protocol(self, now: datetime) -> tuple[str, dict, dict] | None:
        """Снимок и протокол из read-only источника. None — ошибка/не найден."""
        from .meeting import rich_protocol as rp
        from .meeting.compact_publication import requires_protocol_attachment
        from .meeting.models import Completeness
        from .meeting.protocol import BuildInput, MeetingBuilder
        from .meeting.rendering import build_rich_message
        from .meeting.timeline import find_meeting_page
        from .publication_delivery import measure_message
        from .yougile.links import task_url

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
        coverage: dict[str, Any] = {}
        seen: list[str] = []
        for ev in events:
            if ev.task_uuid and ev.task_uuid not in seen:
                seen.append(ev.task_uuid)
        tasks_failed = 0
        histories_failed = 0
        read_card = getattr(src, "read_card", None)
        # Явно запрошенный интервал обязан покрывать все события, которые
        # использованы как доказательство (иначе warning не врёт).
        req_since = self.bounds["day_start"]
        req_until = max(now, self.bounds["protocol"])
        for ev in events:
            ts = getattr(ev, "timestamp", None)
            if isinstance(ts, datetime):
                if ts.tzinfo is None:
                    continue
                req_since = min(req_since, ts)
                req_until = max(req_until, ts)
        for uid in seen:
            data = None
            if callable(read_card):
                try:
                    data = read_card(
                        uid,
                        since=req_since,
                        until=req_until,
                        board_uuid=getattr(self.config, "tasks_board_uuid", None),
                        project_uuid=getattr(self.config, "project_uuid", None),
                    )
                except Exception:  # noqa: BLE001
                    data = None
            if data is not None:
                cov = getattr(data, "coverage", None)
                task = getattr(data, "task", None)
                if task is not None:
                    tasks[uid] = task
                else:
                    tasks_failed += 1
                histories[uid] = list(getattr(data, "events", None) or [])
                if cov is not None:
                    coverage[uid] = cov
                if cov is None or not getattr(cov, "history_fetched", False):
                    histories_failed += 1
                continue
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
                card_coverage=coverage,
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
        raw_team_base = getattr(self.config, "team_base", None)
        # Кликабельные ссылки — только при валидном официальном префиксе.
        team_base = (
            str(raw_team_base).rstrip("/")
            if raw_team_base and task_url(str(raw_team_base).rstrip("/"), "X-1")
            else None
        )
        coverage_arg = coverage or None
        digests, digest_meta = await self._build_protocol_digests(out.doc, now)
        from .meeting import rendering as r

        # Legacy plain text (совместимость вложений/старых путей 0.2.4).
        text = r.render_strict_text(out.doc)
        strict_text = rp.render_digest_strict_text(
            out.doc, digests=digests, coverage=coverage_arg, team_base=team_base
        )
        try:
            parts = rp.build_rich_protocol(
                out.doc, digests=digests, coverage=coverage_arg, team_base=team_base
            )
        except Exception:  # noqa: BLE001 - Rich-рендер недоступен: legacy-сборка ниже
            parts = []
        if not parts:
            from .meeting.compact_publication import build_compact_rich_parts

            parts = build_compact_rich_parts(out.doc, team_base=team_base)
        measures = [measure_message(p) for p in parts]
        rich_exceeds = any(m["errors"] for m in measures)
        payload = parts[0] if len(parts) == 1 else {"parts": parts}
        # Keep the old renderer as a proven, private fallback for a definitive
        # API rejection of the new compact format.  It is used only when it
        # fits the whole document and no part has been delivered yet.
        old_rb = build_rich_message(out.doc)
        _write_private(
            self._art_dir() / "protocol.fallback.rich.json",
            json.dumps(old_rb.rich_message, ensure_ascii=False, allow_nan=False),
        )
        attachment_required = requires_protocol_attachment(out.doc)
        source_complete = bool(board.complete and pages_res.complete and not histories_failed)
        card_coverage_arg = coverage or None
        coverage_warning = rp.coverage_warning(
            card_coverage_arg, source_incomplete=not source_complete
        )
        meta = {
            "completeness": out.completeness.value,
            "source_complete": bool(out.model.source_complete),
            "historical_version": out.model.historical_version,
            "coverage_warning": coverage_warning,
            "blocks": sum(m["blocks"] for m in measures),
            "chars": sum(m["chars"] for m in measures),
            "parts": len(parts),
            "rich_exceeds_limits": rich_exceeds,
            "requires_attachment": attachment_required,
            "strict_text_chars": len(strict_text),
            "team_base_links": team_base is not None,
            "digests": digest_meta,
            "fallback_available": not old_rb.exceeds_limits,
            # Freeze the exact old-renderer payload in cycle metadata.  A
            # retry must not accept replacement artifact content.
            "fallback_rich": old_rb.rich_message if not old_rb.exceeds_limits else None,
            "diagnostics": [e.get("code") for e in out.diagnostics.entries][:20],
        }
        _write_private(self._art_dir() / "protocol.txt", text)
        _write_private(
            self._art_dir() / "protocol.rich.json",
            json.dumps(payload, ensure_ascii=False, allow_nan=False),
        )
        _write_private(
            self._art_dir() / "diagnostics.json",
            json.dumps(meta, ensure_ascii=False, allow_nan=False),
        )
        payload["strict_text"] = strict_text
        return text, meta, payload

    def _schedule_weekly_backup(self, now: datetime) -> None:
        """Fire-and-forget weekly backup after protocol delivery; never raises."""
        if self.mode != "pilot":
            return
        try:
            row = self._cycle_row()
            if row is None or row["protocol_state"] != "delivered":
                return
            from .backup_weekly import schedule_from_pilot

            schedule_from_pilot(self, now)
        except Exception as exc:  # noqa: BLE001 - бэкап не блокирует протокол
            log.warning("weekly backup schedule failed: %s", type(exc).__name__)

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

    async def _attempt_protocol_fallback(
        self, now: datetime, chat_id: int, thread_id: int | None, base: str
    ) -> str:
        """Definitive 4xx rejection of the new format: try the old Rich renderer."""
        from .publication_delivery import measure_message

        row = self._cycle_row()
        meta = {}
        with contextlib.suppress(Exception):
            meta = json.loads(row["protocol_meta"] or "{}")
        info = meta.get("info") if isinstance(meta, dict) else {}
        if not isinstance(info, dict) or not info.get("fallback_available"):
            return "unavailable"
        fallback = info.get("fallback_rich")
        if fallback is None:
            path = self._art_dir() / "protocol.fallback.rich.json"
            try:
                fallback = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return "unavailable"
        fallback = json.loads(json.dumps(fallback, ensure_ascii=False))
        if isinstance(fallback, dict) and fallback.get("blocks") is not None:
            fallback.setdefault("skip_entity_detection", True)
        if measure_message(fallback)["errors"]:
            return "unavailable"
        key = base + ":fallback"
        payload_hash = _sha256_text(json.dumps(fallback, ensure_ascii=False, sort_keys=True))
        with self.repo.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO yougile_delivery"
                "(action_key, cycle_date, kind, state, payload_hash, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (
                    key,
                    self.cycle_date_str(),
                    "protocol",
                    "prepared",
                    payload_hash,
                    _py_iso(now),
                    _py_iso(now),
                ),
            )
        lrow = self.repo.conn.execute(
            "SELECT state, payload_hash FROM yougile_delivery WHERE action_key=?", (key,)
        ).fetchone()
        state = lrow["state"] if lrow else "prepared"
        if state == "delivered":
            return "delivered"
        if state not in ("prepared", "retry"):
            return (
                "delivery_unknown" if state in ("delivery_unknown", "sending") else "not_delivered"
            )
        if lrow is not None and lrow["payload_hash"] and lrow["payload_hash"] != payload_hash:
            # A retry may only reuse the exact payload that was frozen when
            # the fallback ledger row was created.
            return "unavailable"
        now = self._fresh_now(now)
        if now > self.bounds["protocol_retry_until"]:
            self._finish_action(key, now, state="not_delivered", error="protocol_window_closed")
            return "not_delivered"
        if not self._claim_action(key, now):
            lrow = self.repo.conn.execute(
                "SELECT state FROM yougile_delivery WHERE action_key=?", (key,)
            ).fetchone()
            if lrow is not None and lrow["state"] in ("prepared", "retry"):
                return "retry"
            return "delivery_unknown"
        now = self._fresh_now(now)
        if now > self.bounds["protocol_retry_until"]:
            self._finish_action(key, now, state="not_delivered", error="protocol_window_closed")
            return "not_delivered"
        try:
            msg = await self.api.send_rich_message(
                int(chat_id), fallback, message_thread_id=thread_id
            )
        except asyncio.CancelledError:
            self._finish_action(
                key, self._fresh_now(now), state="delivery_unknown", error="cancelled_in_send"
            )
            raise
        except Exception as exc:
            return self._retry_or_fail(key, now, exc, self.bounds["protocol_retry_until"])
        self._finish_action(key, now, state="delivered", message_id=int(msg["message_id"]))
        self.repo.log("yougile_protocol_fallback_delivered", f"cycle={self.cycle_date_str()}")
        return "delivered"

    async def _attempt_protocol_strict_text(
        self, now: datetime, chat_id: int, thread_id: int | None, base: str
    ) -> str:
        """Last-resort strict text when the Rich format is unavailable."""
        row = self._cycle_row()
        if row is None:
            return "unavailable"
        text = row["protocol_text"] or ""
        with contextlib.suppress(Exception):
            rich_payload = json.loads(row["protocol_rich_json"] or "{}")
            if isinstance(rich_payload, dict) and rich_payload.get("strict_text"):
                text = str(rich_payload["strict_text"])
        if not text.strip():
            return "unavailable"
        key = base + ":strict_text"
        payload_hash = _sha256_text(text)
        with self.repo.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO yougile_delivery"
                "(action_key, cycle_date, kind, state, payload_hash, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (
                    key,
                    self.cycle_date_str(),
                    "protocol",
                    "prepared",
                    payload_hash,
                    _py_iso(now),
                    _py_iso(now),
                ),
            )
        lrow = self.repo.conn.execute(
            "SELECT state, payload_hash FROM yougile_delivery WHERE action_key=?", (key,)
        ).fetchone()
        state = lrow["state"] if lrow else "prepared"
        if state == "delivered":
            return "delivered"
        if state not in ("prepared", "retry"):
            return (
                "delivery_unknown" if state in ("delivery_unknown", "sending") else "not_delivered"
            )
        if lrow is not None and lrow["payload_hash"] and lrow["payload_hash"] != payload_hash:
            return "unavailable"
        now = self._fresh_now(now)
        if now > self.bounds["protocol_retry_until"]:
            self._finish_action(
                key,
                now,
                state="not_delivered",
                error="protocol_window_closed",
                from_states=("prepared", "retry", "sending"),
            )
            return "not_delivered"
        if not self._claim_action(key, now):
            lrow = self.repo.conn.execute(
                "SELECT state FROM yougile_delivery WHERE action_key=?", (key,)
            ).fetchone()
            if lrow is not None and lrow["state"] in ("prepared", "retry"):
                return "retry"
            return "delivery_unknown"
        now = self._fresh_now(now)
        if now > self.bounds["protocol_retry_until"]:
            self._finish_action(
                key,
                now,
                state="not_delivered",
                error="protocol_window_closed",
                from_states=("prepared", "retry", "sending"),
            )
            return "not_delivered"
        try:
            if len(text) <= 4000:
                msg = await self.api.send_message(
                    int(chat_id), text, None, message_thread_id=thread_id
                )
            else:
                msg = await self.api.send_document(
                    int(chat_id),
                    text.encode("utf-8"),
                    filename=f"protocol-{self.cycle_date_str()}.txt",
                    caption="Полный текст протокола",
                    message_thread_id=thread_id,
                )
        except asyncio.CancelledError:
            self._finish_action(
                key, self._fresh_now(now), state="delivery_unknown", error="cancelled_in_send"
            )
            raise
        except Exception as exc:
            return self._retry_or_fail(key, now, exc, self.bounds["protocol_retry_until"])
        self._finish_action(key, now, state="delivered", message_id=int(msg["message_id"]))
        self.repo.log("yougile_protocol_strict_text_delivered", f"cycle={self.cycle_date_str()}")
        return "delivered"

    async def _send_protocol_attachment(
        self, now: datetime, chat_id: int, thread_id: int | None, base: str
    ) -> str:
        """Deliver the full protocol.txt attachment required by a wide table."""
        row = self._cycle_row()
        if row is None:
            return "not_delivered"
        key = base + ":attachment"
        digest = _sha256_text(row["protocol_text"] or "")
        with self.repo.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO yougile_delivery"
                "(action_key, cycle_date, kind, state, payload_hash, created_at, updated_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (
                    key,
                    self.cycle_date_str(),
                    "protocol",
                    "prepared",
                    digest,
                    _py_iso(now),
                    _py_iso(now),
                ),
            )
        lrow = self.repo.conn.execute(
            "SELECT state FROM yougile_delivery WHERE action_key=?", (key,)
        ).fetchone()
        state = lrow["state"] if lrow else "prepared"
        if state == "delivered":
            return "delivered"
        if state in ("sending", "delivery_unknown"):
            return "delivery_unknown"
        if state not in ("prepared", "retry"):
            return "not_delivered"
        now = self._fresh_now(now)
        if now > self.bounds["protocol_retry_until"]:
            self._finish_action(key, now, state="not_delivered", error="protocol_window_closed")
            return "not_delivered"
        if not self._claim_action(key, now):
            lrow = self.repo.conn.execute(
                "SELECT state FROM yougile_delivery WHERE action_key=?", (key,)
            ).fetchone()
            if lrow is not None and lrow["state"] in ("prepared", "retry"):
                return "retry"
            return "delivery_unknown"
        now = self._fresh_now(now)
        if now > self.bounds["protocol_retry_until"]:
            self._finish_action(key, now, state="not_delivered", error="protocol_window_closed")
            return "not_delivered"
        try:
            msg = await self.api.send_document(
                int(chat_id),
                (row["protocol_text"] or "").encode("utf-8"),
                filename=f"protocol-{self.cycle_date_str()}.txt",
                caption="Полный текст протокола",
                message_thread_id=thread_id,
            )
        except asyncio.CancelledError:
            self._finish_action(
                key, self._fresh_now(now), state="delivery_unknown", error="cancelled_in_send"
            )
            raise
        except Exception as exc:
            return self._retry_or_fail(key, now, exc, self.bounds["protocol_retry_until"])
        self._finish_action(key, now, state="delivered", message_id=int(msg["message_id"]))
        return "delivered"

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
        base = action_key("protocol", self.pilot_date, target)
        try:
            payload = json.loads(row["protocol_rich_json"])
            meta = json.loads(row["protocol_meta"] or "{}")
        except (TypeError, ValueError):
            payload, meta = {}, {}
        info = meta.get("info") if isinstance(meta, dict) else {}
        attachment = bool(info.get("requires_attachment")) if isinstance(info, dict) else False

        async def finish_after_fallback(outcome: str, *, include_attachment: bool = True) -> None:
            if outcome == "delivered":
                if attachment and include_attachment:
                    att = await self._send_protocol_attachment(now, int(chat_id), thread_id, base)
                    if att == "delivered":
                        self._update_cycle(now, protocol_state="delivered")
                    elif att == "retry":
                        self._update_cycle(now, protocol_state="ready")
                    elif att == "delivery_unknown":
                        self._update_cycle(now, protocol_state="delivery_unknown")
                    else:
                        self._update_cycle(now, protocol_state="not_delivered")
                else:
                    self._update_cycle(now, protocol_state="delivered")
            elif outcome == "delivery_unknown":
                self._update_cycle(now, protocol_state="delivery_unknown")
            elif outcome == "retry":
                self._update_cycle(now, protocol_state="ready")
            else:
                self._update_cycle(now, protocol_state="not_delivered")

        # Resume an already-started old-renderer fallback (e.g. after a 429).
        fb = self.repo.conn.execute(
            "SELECT state FROM yougile_delivery WHERE action_key=?", (base + ":fallback",)
        ).fetchone()
        if fb is not None and fb["state"] in ("prepared", "retry", "delivered"):
            outcome = await self._attempt_protocol_fallback(now, int(chat_id), thread_id, base)
            if outcome in ("delivered", "delivery_unknown"):
                await finish_after_fallback(outcome)
                return
            if outcome == "retry":
                await finish_after_fallback("retry")
                return
            # Старый Rich-рендер недоступен — strict text как последний резерв.
            outcome = await self._attempt_protocol_strict_text(now, int(chat_id), thread_id, base)
            if outcome in ("delivered", "delivery_unknown", "retry"):
                await finish_after_fallback(outcome, include_attachment=False)
            else:
                await finish_after_fallback(outcome)
            return
        strict = self.repo.conn.execute(
            "SELECT state FROM yougile_delivery WHERE action_key=?", (base + ":strict_text",)
        ).fetchone()
        if strict is not None and strict["state"] in ("prepared", "retry", "delivered"):
            outcome = await self._attempt_protocol_strict_text(now, int(chat_id), thread_id, base)
            await finish_after_fallback(outcome, include_attachment=False)
            return
        parts = payload.get("parts") if isinstance(payload, dict) else None
        if not isinstance(parts, list) or not parts:
            parts = [payload]
        multi = len(parts) > 1
        items: list[dict] = []
        for i, part in enumerate(parts):
            key = f"{base}:part:{i + 1}:{len(parts)}" if multi else base
            items.append({"key": key, "kind": "message", "part": part, "index": i})
        if attachment:
            items.append({"key": base + ":attachment", "kind": "attachment", "index": len(parts)})
        # Insert all pieces once; only prepared/retry pieces are ever claimed.
        with self.repo.tx() as c:
            for item in items:
                if item["kind"] == "message":
                    digest = (
                        _sha256_text(json.dumps(item["part"], ensure_ascii=False, sort_keys=True))
                        if multi
                        else _sha256_text(row["protocol_rich_json"])
                    )
                else:
                    digest = _sha256_text(row["protocol_text"] or "")
                c.execute(
                    "INSERT OR IGNORE INTO yougile_delivery"
                    "(action_key, cycle_date, kind, state, payload_hash, created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (
                        item["key"],
                        self.cycle_date_str(),
                        "protocol",
                        "prepared",
                        digest,
                        _py_iso(now),
                        _py_iso(now),
                    ),
                )
        states = {
            r["action_key"]: r["state"]
            for r in self.repo.conn.execute(
                "SELECT action_key, state FROM yougile_delivery WHERE action_key IN ("
                + ",".join("?" for _ in items)
                + ")",
                tuple(i["key"] for i in items),
            )
        }
        delivered_messages = sum(
            1 for it in items if it["kind"] == "message" and states.get(it["key"]) == "delivered"
        )
        for item in items:
            key = item["key"]
            lrow = self.repo.conn.execute(
                "SELECT state FROM yougile_delivery WHERE action_key=?", (key,)
            ).fetchone()
            state = lrow["state"] if lrow else "prepared"
            if state == "delivered":
                continue
            if state in ("sending", "delivery_unknown"):
                self._update_cycle(now, protocol_state="delivery_unknown")
                return
            if state not in ("prepared", "retry"):
                self._update_cycle(now, protocol_state="not_delivered")
                return
            now = self._fresh_now(now)
            if now > self.bounds["protocol_retry_until"]:
                self._finish_action(key, now, state="not_delivered", error="protocol_window_closed")
                self._update_cycle(now, protocol_state="not_delivered")
                return
            if not self._claim_action(key, now):
                return
            now = self._fresh_now(now)
            if now > self.bounds["protocol_retry_until"]:
                self._finish_action(key, now, state="not_delivered", error="protocol_window_closed")
                self._update_cycle(now, protocol_state="not_delivered")
                return
            try:
                if item["kind"] == "message":
                    msg = await self.api.send_rich_message(
                        int(chat_id), item["part"], message_thread_id=thread_id
                    )
                else:
                    msg = await self.api.send_document(
                        int(chat_id),
                        (row["protocol_text"] or "").encode("utf-8"),
                        filename=f"protocol-{self.cycle_date_str()}.txt",
                        caption="Полный текст протокола",
                        message_thread_id=thread_id,
                    )
            except asyncio.CancelledError:
                self._finish_action(
                    key, self._fresh_now(now), state="delivery_unknown", error="cancelled_in_send"
                )
                self._update_cycle(now, protocol_state="delivery_unknown")
                raise
            except Exception as exc:
                status = int(getattr(exc, "status", 0) or 0)
                can_fallback = (
                    item["kind"] == "message"
                    and item["index"] == 0
                    and delivered_messages == 0
                    and status == 400
                )
                outcome = self._retry_or_fail(key, now, exc, self.bounds["protocol_retry_until"])
                if can_fallback:
                    fb_outcome = await self._attempt_protocol_fallback(
                        now, int(chat_id), thread_id, base
                    )
                    if fb_outcome in ("delivered", "delivery_unknown", "retry"):
                        await finish_after_fallback(fb_outcome)
                    else:
                        text_outcome = await self._attempt_protocol_strict_text(
                            now, int(chat_id), thread_id, base
                        )
                        if text_outcome in ("delivered", "delivery_unknown", "retry"):
                            await finish_after_fallback(
                                text_outcome, include_attachment=False
                            )
                        else:
                            self._update_cycle(now, protocol_state="rich_rejected")
                    return
                if outcome == "retry":
                    self._update_cycle(now, protocol_state="ready")
                elif outcome == "delivery_unknown":
                    self._update_cycle(now, protocol_state="delivery_unknown")
                else:
                    rejected = status == 400
                    self._update_cycle(
                        now,
                        protocol_state=(
                            "rich_rejected"
                            if rejected and item["kind"] == "message"
                            else "not_delivered"
                        ),
                    )
                return
            self._finish_action(key, now, state="delivered", message_id=int(msg["message_id"]))
            if item["kind"] == "message":
                delivered_messages += 1
        self._update_cycle(now, protocol_state="delivered")
        self.repo.log(
            "yougile_protocol_delivered", f"cycle={self.cycle_date_str()} parts={len(parts)}"
        )

    # ==== главный тик ====
    async def _refresh_pending_screens(self, now: datetime) -> None:
        """Довести экраны, отложенные из-за занятого per-user lock."""
        cycle = self._cycle_row()
        plan, _err = self._read_frozen_plan(cycle) if cycle is not None else (None, None)
        if plan is None:
            return
        ver = int(cycle["plan_version"] or plan["plan_version"])
        rows = self.repo.conn.execute(
            "SELECT * FROM yougile_polls WHERE cycle_date=? AND version=? AND state='delivered'"
            " AND refresh_pending=1 ORDER BY tg_user_id",
            (self.cycle_date_str(), ver),
        ).fetchall()
        seen: set[int] = set()
        for poll in rows:
            tid = int(poll["tg_user_id"])
            mid = poll["active_message_id"] or poll["message_id"]
            if tid in seen or not mid or not self._may_send(tid):
                continue
            seen.add(tid)
            await self._ui_refresh_clicked(tid, ver, now, int(mid))
        screens = self.repo.conn.execute(
            "SELECT * FROM yougile_ui_screens WHERE cycle_date=? AND version=?"
            " AND refresh_pending=1 AND message_id IS NOT NULL ORDER BY tg_user_id",
            (self.cycle_date_str(), ver),
        ).fetchall()
        for row in screens:
            tid = int(row["tg_user_id"])
            if tid in seen or not self._may_send(tid):
                continue
            seen.add(tid)
            await self._ui_refresh_clicked(tid, ver, now, int(row["message_id"]))

    async def tick(self, now: datetime | None = None) -> None:
        now = now or self.clock.now()
        if self.mode == "legacy":
            return
        self.sync_cycle(now)
        if not self.in_window(now):
            if self.mode == "pilot" and self.b_enabled and self._cycle_row() is not None:
                from . import yougile_whois

                await yougile_whois.reconcile_pending(self, now)
            local = now.astimezone(MSK)
            if local > self.bounds["protocol_retry_until"]:
                # G14: закрытое окно протокола всё равно сверяем с ledger
                # (смена часов после claim или ручной not_delivered в журнале).
                self._reconcile_unknown(now, stale_seconds=120)
                self._sync_protocol_state_from_ledger(now)
            if self.mode == "pilot" and now >= self.bounds["protocol"]:
                self._schedule_weekly_backup(now)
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
            from . import yougile_whois

            await yougile_whois.tick(self, now)
            from . import yougile_reissue

            await yougile_reissue.resume_pending(self, now)
            await self._refresh_pending_screens(now)
            if self.bounds["survey"] <= now < self.bounds["deadline"]:
                just_sent = set(await self._send_polls(now))
                await self._send_plan_updates(now)
                await self._send_plan_retires(now)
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
                        part_rows = c.execute(
                            "SELECT state FROM yougile_delivery"
                            " WHERE kind='summary' AND action_key LIKE ?",
                            (summary_akey + ":part:%",),
                        ).fetchall()
                        base_ok = bool(srow and srow["state"] == "delivered")
                        if part_rows:
                            published = (
                                base_ok
                                and all(r["state"] == "delivered" for r in part_rows)
                                or (
                                    srow is None
                                    and all(r["state"] == "delivered" for r in part_rows)
                                )
                            )
                        else:
                            published = base_ok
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
            self._schedule_weekly_backup(now)
        elif self.mode == "pilot" and now >= self.bounds["protocol"]:
            # Повторные тики после доставки: schedule_from_pilot вернёт тот же
            # pending task либо дотолкает durable-бэкап, не блокируя протокол.
            self._schedule_weekly_backup(now)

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
