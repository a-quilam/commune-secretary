"""Weekly private JSON backup of the YouGile project (mandate 0.2.5).

The module is a thin orchestration layer around the read-only
``commune_secretary.yougile_backup`` collector:

* ``collect`` is called through an adapter over ``MCPSource.call_tool``;
* scope is exactly one project id resolved from env/config (never hardcoded);
* all boards are captured: tree, stickers, all tasks (complete=null, archived
  false/true with all cursors and totalItems checks), task messages with full
  pagination (newest page first), KB pages with all chunks, board events for
  the weekly interval (previous Wednesday 06:00 MSK -> current Wednesday
  06:00 MSK);
* the resulting bytes get a stable SHA-256 that is written into a private
  manifest and into the independent durable delivery ledger;
* storage is private: directories 0700, files 0600, under ``data/...`` which
  is git-ignored; paths inside ``.git`` are rejected;
* a partial capture is marked honestly (``complete_for_requested_scope`` and
  manifest ``complete``);
* delivery is a separate ``sendDocument`` state machine in
  :mod:`commune_secretary.backup_delivery`; it does not share action keys with
  the Rich protocol and never blocks the 06:00 protocol.

Card 5 integration point (``yougile_pilot.py`` is outside this card's zone):
call :func:`schedule_from_pilot` from ``YougilePilot.tick`` immediately after
the protocol block (after ``await self._run_protocol(now)``)::

    from .backup_weekly import schedule_from_pilot

    if self.mode == "pilot":
        schedule_from_pilot(self, now)

``schedule_from_pilot`` runs one background task in the existing event loop
and reuses the pilot's ``repo``/``api``/``clock``/source factory, so no second
bot instance is created.  The task is short-lived and idempotent: capture is
done once per cycle (private manifest is the durable marker), plans are
stable, and only undelivered safe pieces are retried.  For tests or scripts
``await run_from_pilot(pilot, now)`` gives the same work synchronously with
respect to the caller.  The optional second call before the early ``return``
in ``tick`` (outside the protocol window) resumes durable delivery of a backup
that was already captured; it is a no-op when nothing is pending.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .backup_delivery import (
    DEFAULT_MAX_DOCUMENT_BYTES,
    BackupDelivery,
    backup_action_key,
    backup_caption,
    pieces_for_raw,
    reassemble_parts,
    sha256_bytes,
)
from .clock import SystemClock
from .storage import Repo
from .yougile_backup import (
    SECRET_VALUE_RE,
    BackupError,
    atomic_write,
    collect,
    encode,
    group_copy,
)

log = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "Europe/Moscow"
DEFAULT_PROTOCOL_TIME = "06:00"
MANIFEST_SCHEMA = "horsec.yougile.backup.manifest/v1"
MANIFEST_VERSION = 1
ENV_PROJECT_NAMES = ("SECRETARY_YOUGILE_PROJECT_ID", "YOUGILE_PROJECT_ID")
META_CAPTURED_PREFIX = "yougile_backup_captured:"

_SECRET_VALUE_RE = SECRET_VALUE_RE
_PRIVATE_KEY_NAMES = {
    "email",
    "phone",
    "phonenumber",
    "avatar",
    "avatarurl",
    "password",
    "token",
    "accesstoken",
    "refreshtoken",
    "authorization",
    "cookie",
    "secret",
    "privatekey",
    "apikey",
    "api_key",
    "bot_token",
}


# ==== scope and time (Clock is always injected) ====
def resolve_project_id(
    settings: Any = None,
    *,
    environ: Mapping[str, str] | None = None,
    yougile_config: Any = None,
) -> str:
    """Project id from env/config; raises instead of falling back to a literal."""
    env = os.environ if environ is None else environ
    for name in ENV_PROJECT_NAMES:
        raw = str(env.get(name) or "").strip()
        if raw:
            return raw
    if yougile_config is not None:
        raw = str(getattr(yougile_config, "project_uuid", "") or "").strip()
        if raw:
            return raw
    if settings is not None:
        for attr in ("yougile_project_id", "yougile_project_uuid", "project_id"):
            raw = str(getattr(settings, attr, "") or "").strip()
            if raw:
                return raw
        nested = getattr(settings, "yougile", None)
        if nested is not None:
            raw = str(getattr(nested, "project_uuid", "") or "").strip()
            if raw:
                return raw
    from .yougile.config import YouGileConfig

    raw = str(YouGileConfig().project_uuid or "").strip()
    if not raw:
        raise BackupError("project_id_missing")
    return raw


def _as_date(value: date | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value)


def _aware(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def weekly_window(
    cycle_date: date | str,
    *,
    timezone: str = DEFAULT_TIMEZONE,
    protocol_time: str = DEFAULT_PROTOCOL_TIME,
) -> dict[str, Any]:
    """Protocol moment and event interval for a Tuesday cycle date.

    Current boundary is Wednesday 06:00 MSK after the meeting; the history
    interval starts at the previous Wednesday 06:00 MSK (the previous morning
    boundary).
    """
    day = _as_date(cycle_date)
    if day.weekday() != 1:
        raise BackupError("cycle_date_is_not_tuesday")
    hour, minute = (int(x) for x in protocol_time.split(":"))
    tz = ZoneInfo(timezone)
    protocol_at = datetime.combine(day + timedelta(days=1), time(hour, minute), tzinfo=tz)
    history_start = protocol_at - timedelta(days=7)
    return {
        "cycle_date": day.isoformat(),
        "timezone": timezone,
        "protocol_at": protocol_at,
        "history_start": history_start,
        "history_end": protocol_at,
        "cycle_end": protocol_at + timedelta(days=7),
    }


def current_cycle_date(now: datetime, *, timezone: str = DEFAULT_TIMEZONE) -> date:
    """Tuesday cycle date owning ``now`` (protocol is Wednesday 06:00)."""
    local = _aware(now).astimezone(ZoneInfo(timezone))
    day = local.date()
    days_back = (day.weekday() - 1) % 7
    return day - timedelta(days=days_back)


def is_backup_due(now: datetime, cycle_date: date | str, *, timezone: str = DEFAULT_TIMEZONE) -> bool:
    now_aware = _aware(now)
    window = weekly_window(cycle_date, timezone=timezone)
    return window["protocol_at"] <= now_aware < window["cycle_end"]


# ==== adapter over MCPSource.call_tool ====
def mcp_call(source: Any) -> Callable[[str, dict], dict]:
    """Adapt an MCPSource-like object to ``yougile_backup.Call``."""
    call_tool = getattr(source, "call_tool", None)
    if not callable(call_tool):
        raise BackupError("source_has_no_call_tool")

    def call(logical: str, arguments: dict) -> dict:
        result = call_tool(logical, dict(arguments))
        if not isinstance(result, dict):
            raise BackupError("invalid_mcp_response")
        return result

    return call


# ==== private storage ====
def _private_dir(path: Path) -> Path:
    path = Path(path)
    if ".git" in path.parts:
        raise BackupError("backup_inside_git_dir")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        path.chmod(0o700)
    return path


def _private_file(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.chmod(0o600)


def default_backup_base(settings: Any = None) -> Path:
    artifacts = getattr(settings, "yougile_artifacts_dir", None) or "data/yougile"
    return Path(artifacts) / "backup"


# ==== capture + private manifest ====
def _coverage(snapshot: dict[str, Any]) -> dict[str, Any]:
    boards = snapshot.get("boards") if isinstance(snapshot.get("boards"), list) else []
    errors = snapshot.get("errors") if isinstance(snapshot.get("errors"), list) else []
    tasks = sum(len(b.get("tasks") or []) for b in boards if isinstance(b, dict))
    pages = sum(len(b.get("pages") or []) for b in boards if isinstance(b, dict))
    stickers = sum(len(b.get("stickers") or []) for b in boards if isinstance(b, dict))
    events = sum(len(b.get("events") or []) for b in boards if isinstance(b, dict))
    task_inventory = sum(
        len(b.get("task_inventory") or []) for b in boards if isinstance(b, dict)
    )
    page_inventory = sum(
        len(b.get("page_inventory") or []) for b in boards if isinstance(b, dict)
    )
    return {
        "complete": bool(snapshot.get("complete_for_requested_scope"))
        and not errors,
        "boards": len(boards),
        "task_inventory": task_inventory,
        "tasks": tasks,
        "page_inventory": page_inventory,
        "pages": pages,
        "stickers": stickers,
        "events": events,
        "errors": len(errors),
        "error_stages": sorted(
            {str(e.get("stage")) for e in errors if isinstance(e, dict) and e.get("stage")}
        ),
    }


def recovery_instructions(cycle_date: str) -> str:
    return (
        f"Восстановление резервной копии YouGile за цикл {cycle_date}.\n"
        "Копия носит справочный характер и НЕ является нативным экспортом YouGile.\n"
        "1. Проверьте целостность: sha256 файла бэкапа должен совпадать с manifest.sha256; "
        "для частых частей соберите data-строки по порядку (см. reassembly) и сверьте sha256.\n"
        "2. Выполните локальную проверку структуры (validate_backup) — она ничего не пишет.\n"
        "3. Откройте JSON только для чтения; при необходимости используйте group_copy "
        "с явно проверенным списком доступных досок и вычищенными секретами.\n"
        "4. Восстановление в YouGile выполняется ТОЛЬКО вручную на копии/тестовом проекте: "
        "никаких автоматических вызовов write-инструментов MCP, никаких записей в боевой проект.\n"
        "5. Вложения/бинарные файлы и удалённые сущности в копию не входят; события — "
        "только за запрошенный недельный интервал.\n"
        "6. При неполной копии (complete=false / errors непусты) сначала устраните причину "
        "ошибок и повторите захват в следующем цикле; не додумывайте отсутствующие данные."
    )


def run_capture(
    call: Callable[[str, dict], dict],
    *,
    project_id: str,
    cycle_date: date | str,
    clock: Any,
    base_dir: Path | str,
    phase: str = "after",
    timezone: str = DEFAULT_TIMEZONE,
    max_bytes: int = DEFAULT_MAX_DOCUMENT_BYTES,
    history_start: str | None = None,
    history_end: str | None = None,
) -> dict[str, Any]:
    """Collect the project snapshot and store it privately with a manifest."""
    if not project_id or not str(project_id).strip():
        raise BackupError("project_id_missing")
    if ".git" in Path(base_dir).parts:
        raise BackupError("backup_inside_git_dir")
    day = _as_date(cycle_date)
    cycle = day.isoformat()
    window = weekly_window(day, timezone=timezone)
    start_iso = history_start or window["history_start"].isoformat()
    end_iso = history_end or window["history_end"].isoformat()
    captured_at = _aware(clock.now())

    snapshot = collect(
        call,
        project_id=str(project_id),
        cycle_date=cycle,
        history_start=start_iso,
        history_end=end_iso,
        phase=phase,
        clock=lambda: _aware(clock.now()).isoformat(),
    )
    snapshot["schema_version"] = MANIFEST_VERSION
    raw = encode(snapshot)
    sha = hashlib.sha256(raw).hexdigest()
    cycle_dir = _private_dir(Path(base_dir) / cycle)
    backup_path = cycle_dir / f"yougile-backup-{cycle}.json"
    written_sha = atomic_write(backup_path, snapshot)
    _private_file(backup_path)
    if written_sha != sha:
        raise BackupError("backup_hash_mismatch_after_write")

    pieces = pieces_for_raw(cycle, raw, max_bytes=max_bytes)
    piece_index: list[dict[str, Any]] = []
    for piece in pieces:
        payload = json.loads(piece["raw"].decode("utf-8"))
        piece_path = cycle_dir / piece["filename"]
        written = atomic_write(piece_path, payload)
        _private_file(piece_path)
        if written != piece["sha256"]:
            raise BackupError("backup_part_hash_mismatch_after_write")
        piece["path"] = str(piece_path)
        piece_index.append(
            {
                "role": piece["role"],
                "part": piece["part"],
                "parts": piece["parts"],
                "filename": piece["filename"],
                "sha256": piece["sha256"],
                "size": piece["size"],
            }
        )

    coverage = _coverage(snapshot)
    manifest_name = f"manifest-{cycle}.json"
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "schema_version": MANIFEST_VERSION,
        "cycle_date": cycle,
        "phase": phase,
        "project_id": str(project_id),
        "timezone": timezone,
        "capture_started": snapshot.get("capture_started"),
        "capture_finished": snapshot.get("capture_finished"),
        "generated_at": captured_at.isoformat(),
        "history_range": snapshot.get("history_range"),
        "coverage": coverage,
        "complete": coverage["complete"],
        "errors": snapshot.get("errors", []),
        "limitations": snapshot.get("limitations", []),
        "sha256": sha,
        "size_bytes": len(raw),
        "files": {
            "backup": backup_path.name,
            "manifest": manifest_name,
            "parts": [
                p["filename"] for p in piece_index if p["role"] in {"part", "manifest"}
            ],
        },
        "delivery": {
            "max_bytes": max_bytes,
            "multipart": len(pieces) > 1,
            "piece_count": len(pieces),
            "pieces": piece_index,
        },
        "restore_instructions": recovery_instructions(cycle),
    }
    manifest_path = cycle_dir / manifest_name
    atomic_write(manifest_path, manifest)
    _private_file(manifest_path)
    return {
        "cycle_date": cycle,
        "manifest": manifest,
        "manifest_path": str(manifest_path),
        "backup_path": str(backup_path),
        "sha256": sha,
        "pieces": pieces,
        "cycle_dir": str(cycle_dir),
    }


def load_manifest(path: Path | str) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA:
        raise BackupError("invalid_manifest")
    return data


def validate_backup(manifest_path: Path | str) -> dict[str, Any]:
    """Offline structural verification; never writes to YouGile or the backup."""
    mpath = Path(manifest_path)
    manifest = load_manifest(mpath)
    for key in (
        "schema_version",
        "cycle_date",
        "project_id",
        "timezone",
        "capture_started",
        "capture_finished",
        "history_range",
        "coverage",
        "complete",
        "errors",
        "sha256",
        "files",
        "delivery",
    ):
        if key not in manifest:
            raise BackupError(f"manifest_missing_{key}")
    base = mpath.parent
    backup_path = base / str(manifest["files"].get("backup") or "")
    if not backup_path.is_file():
        raise BackupError("backup_file_missing")
    raw = backup_path.read_bytes()
    if sha256_bytes(raw) != manifest["sha256"]:
        raise BackupError("backup_sha256_mismatch")
    if len(raw) != int(manifest.get("size_bytes", -1)):
        raise BackupError("backup_size_mismatch")
    snapshot = json.loads(raw.decode("utf-8"))
    if not isinstance(snapshot, dict) or snapshot.get("schema") != "horsec.yougile.backup/v1":
        raise BackupError("invalid_backup_schema")
    if snapshot.get("project_id") != manifest["project_id"]:
        raise BackupError("backup_project_mismatch")
    if snapshot.get("cycle_date") != manifest["cycle_date"]:
        raise BackupError("backup_cycle_mismatch")
    errors = snapshot.get("errors")
    if not isinstance(errors, list):
        raise BackupError("invalid_errors")
    if bool(snapshot.get("complete_for_requested_scope")) != (not errors):
        raise BackupError("complete_flag_inconsistent")
    if bool(manifest["complete"]) != bool(snapshot.get("complete_for_requested_scope")):
        raise BackupError("manifest_complete_inconsistent")
    if _coverage(snapshot) != manifest["coverage"]:
        raise BackupError("coverage_mismatch")
    if not isinstance(snapshot.get("boards"), list):
        raise BackupError("invalid_boards")
    dangling_page_cursors: list[str] = []
    diagnostics: list[dict[str, Any]] = []
    for board in snapshot["boards"]:
        if not isinstance(board, dict) or not isinstance(board.get("board"), dict):
            raise BackupError("invalid_board_entry")
        for field in ("tasks", "pages", "stickers", "events"):
            if not isinstance(board.get(field), list):
                raise BackupError("invalid_board_" + field)
        for page in board["pages"]:
            if isinstance(page, dict) and page.get("nextCursor") is not None:
                page_id = str(page.get("id") or "")
                dangling_page_cursors.append(page_id)
                diagnostics.append(
                    {"stage": "page", "entity": page_id, "code": "dangling_page_cursor"}
                )

    delivery = manifest["delivery"]
    pieces = delivery.get("pieces") if isinstance(delivery, dict) else None
    if not isinstance(pieces, list) or not pieces:
        raise BackupError("invalid_delivery_manifest")
    if manifest["cycle_date"] not in manifest["files"].get("backup", ""):
        raise BackupError("unexpected_backup_filename")
    data_parts: list[bytes] = []
    for entry in pieces:
        if not isinstance(entry, dict):
            raise BackupError("invalid_delivery_piece")
        pfile = base / str(entry.get("filename") or "")
        if not pfile.is_file():
            raise BackupError("backup_piece_missing")
        praw = pfile.read_bytes()
        if sha256_bytes(praw) != entry.get("sha256"):
            raise BackupError("backup_piece_sha256_mismatch")
        if len(praw) != int(entry.get("size", -1)):
            raise BackupError("backup_piece_size_mismatch")
        role = entry.get("role")
        if role == "backup":
            if praw != raw:
                raise BackupError("backup_single_piece_mismatch")
        elif role == "part":
            obj = json.loads(praw.decode("utf-8"))
            if obj.get("backup_sha256") != manifest["sha256"]:
                raise BackupError("backup_part_full_hash_mismatch")
            data_parts.append(praw)
        elif role == "manifest":
            obj = json.loads(praw.decode("utf-8"))
            if obj.get("backup_sha256") != manifest["sha256"]:
                raise BackupError("backup_manifest_hash_mismatch")
        else:
            raise BackupError("unknown_piece_role")
    if data_parts:
        rebuilt = reassemble_parts([bytes(p) for p in data_parts])
        if rebuilt != raw:
            raise BackupError("backup_reassembly_mismatch")
    return {
        "ok": True,
        "cycle_date": manifest["cycle_date"],
        "sha256": manifest["sha256"],
        "complete": bool(manifest["complete"]) and not dangling_page_cursors,
        "coverage": manifest["coverage"],
        "multipart": bool(delivery.get("multipart")),
        "restore_instructions": manifest.get("restore_instructions"),
        "diagnostics": diagnostics,
    }


# ==== sanitized group copy ====
def _check_no_secrets(obj: Any, path: str = "$") -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if str(key).lower() in _PRIVATE_KEY_NAMES:
                raise BackupError("secret_key_in_group_copy")
            _check_no_secrets(value, f"{path}.{key}")
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            _check_no_secrets(value, f"{path}[{i}]")
    elif isinstance(obj, str) and _SECRET_VALUE_RE.search(obj):
        raise BackupError("secret_value_in_group_copy")


def safe_group_copy(
    snapshot: dict[str, Any],
    *,
    allowed_board_ids: set[str],
    expected_board_ids: set[str] | None = None,
) -> dict[str, Any]:
    """``group_copy`` plus explicit ACL and secret checks."""
    allowed = {str(x) for x in allowed_board_ids}
    if not allowed:
        raise BackupError("empty_allowed_board_ids")
    boards = snapshot.get("boards") if isinstance(snapshot.get("boards"), list) else []
    actual = {
        str(b["board"].get("id"))
        for b in boards
        if isinstance(b, dict) and isinstance(b.get("board"), dict)
    }
    if not allowed <= actual:
        raise BackupError("unknown_allowed_board")
    if expected_board_ids is not None and allowed != {str(x) for x in expected_board_ids}:
        raise BackupError("allowed_board_acl_mismatch")
    copy = group_copy(snapshot, allowed_board_ids=allowed)
    _check_no_secrets(copy)
    if any(str(k).lower() in _PRIVATE_KEY_NAMES for k in copy):
        raise BackupError("secret_key_in_group_copy")
    return copy


# ==== runner / async adapter for the existing runtime ====
class WeeklyBackupRunner:
    """One idempotent backup worker using the existing repo/api/source."""

    def __init__(
        self,
        *,
        repo: Repo,
        api: Any,
        settings: Any,
        clock: Any,
        source_factory: Callable[[], Any] | None = None,
        config: Any = None,
        base_dir: Path | str | None = None,
        max_bytes: int = DEFAULT_MAX_DOCUMENT_BYTES,
        environ: Mapping[str, str] | None = None,
        timezone: str = DEFAULT_TIMEZONE,
        phase: str = "after",
        delivery: BackupDelivery | None = None,
    ):
        self.repo = repo
        self.api = api
        self.settings = settings
        self.clock = clock
        self.source_factory = source_factory
        self.config = config
        self.base_dir = Path(base_dir) if base_dir is not None else default_backup_base(settings)
        self.max_bytes = max_bytes
        self.environ = environ
        self.timezone = timezone
        self.phase = phase
        self.delivery = delivery or BackupDelivery(repo, api)

    def _cycle_dir(self, cycle: str) -> Path:
        return Path(self.base_dir) / cycle

    def _manifest_path(self, cycle: str) -> Path:
        return self._cycle_dir(cycle) / f"manifest-{cycle}.json"

    def _marker(self, cycle: str) -> str:
        return f"{META_CAPTURED_PREFIX}{cycle}"

    def _pieces_from_manifest(self, manifest: dict[str, Any], cycle: str) -> list[dict[str, Any]]:
        cycle_dir = self._cycle_dir(cycle)
        backup_path = cycle_dir / str(manifest["files"]["backup"])
        raw = backup_path.read_bytes()
        if sha256_bytes(raw) != manifest["sha256"]:
            raise BackupError("backup_sha256_mismatch")
        max_bytes = int(manifest["delivery"]["max_bytes"])
        pieces = pieces_for_raw(cycle, raw, max_bytes=max_bytes)
        entries = manifest["delivery"]["pieces"]
        if len(entries) != len(pieces):
            raise BackupError("backup_plan_changed")
        for piece, entry in zip(pieces, entries, strict=True):
            if entry.get("filename") != piece["filename"] or entry.get("sha256") != piece["sha256"]:
                raise BackupError("backup_plan_hash_mismatch")
            piece["path"] = str(cycle_dir / piece["filename"])
        return pieces

    def _capture(self, cycle: str, now: datetime) -> dict[str, Any]:
        project_id = resolve_project_id(
            self.settings,
            environ=self.environ,
            yougile_config=self.config,
        )
        source = self.source_factory() if self.source_factory is not None else None
        if source is None:
            from .yougile.mcp_source import MCPSource

            source = MCPSource.from_env(config=self.config)
            initialize = getattr(source, "initialize", None)
            if callable(initialize):
                initialize()
        return run_capture(
            mcp_call(source),
            project_id=project_id,
            cycle_date=cycle,
            clock=self.clock,
            base_dir=self.base_dir,
            phase=self.phase,
            timezone=self.timezone,
            max_bytes=self.max_bytes,
        )

    async def tick(
        self,
        now: datetime | None = None,
        *,
        cycle_date: date | str | None = None,
    ) -> dict[str, Any]:
        current = _aware(now if now is not None else self.clock.now())
        cycle_day = _as_date(cycle_date) if cycle_date is not None else current_cycle_date(
            current, timezone=self.timezone
        )
        cycle = cycle_day.isoformat()
        window = weekly_window(cycle_day, timezone=self.timezone)
        if current < window["protocol_at"]:
            return {"cycle_date": cycle, "state": "not_due"}
        self.delivery.recover_stale(cycle_date=cycle, now=current)
        manifest_path = self._manifest_path(cycle)
        manifest: dict[str, Any] | None = None
        if manifest_path.is_file():
            manifest = load_manifest(manifest_path)
        elif self.repo.meta_get(self._marker(cycle)) is not None:
            return {"cycle_date": cycle, "state": "capture_missing"}
        if manifest is None:
            try:
                captured = await asyncio.to_thread(self._capture, cycle, current)
            except Exception as exc:  # noqa: BLE001 - backup must never break protocol
                log.warning("weekly backup capture failed: %s", type(exc).__name__)
                return {"cycle_date": cycle, "state": "capture_failed", "error": type(exc).__name__}
            manifest = captured["manifest"]
            pieces = captured["pieces"]
        else:
            try:
                pieces = self._pieces_from_manifest(manifest, cycle)
            except BackupError as exc:
                log.warning("weekly backup manifest invalid: %s", exc)
                return {"cycle_date": cycle, "state": "manifest_invalid", "error": str(exc)}

        chat_id = getattr(self.settings, "target_chat_id", None)
        thread_id = getattr(self.settings, "target_thread_id", None)
        if chat_id is None:
            return {
                "cycle_date": cycle,
                "state": "not_configured",
                "manifest_path": str(manifest_path),
            }
        # Fresh time at each send/error-handling point: secs spent in capture or
        # a long send must not be swallowed by the stale pre-capture `current`.
        fresh_now: Callable[[], datetime] = (
            self.clock.now if self.clock is not None else (lambda: current)
        )
        try:
            awaited = self.delivery.ensure_plan(
                cycle_date=cycle,
                chat_id=int(chat_id),
                thread_id=thread_id,
                pieces=pieces,
                now=current,
            )
            if self.repo.meta_get(self._marker(cycle)) is None:
                meta_value = json.dumps(
                    {
                        "sha256": manifest["sha256"],
                        "manifest": str(manifest_path),
                        "at": current.isoformat(),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                self.repo.meta_set(self._marker(cycle), meta_value)
            summary = await self.delivery.deliver(
                cycle_date=cycle,
                chat_id=int(chat_id),
                thread_id=thread_id,
                pieces=pieces,
                caption=backup_caption(cycle),
                now=fresh_now,
                deadline=None,
            )
        except BackupError as exc:
            log.warning("weekly backup delivery refused: %s", exc)
            return {"cycle_date": cycle, "state": "plan_error", "error": str(exc)}
        return {
            **summary,
            "cycle_date": cycle,
            "manifest_path": str(manifest_path),
            "action_keys": awaited,
            "action_root": backup_action_key(cycle, int(chat_id), thread_id),
            "caption": backup_caption(cycle),
            "sha256": manifest["sha256"],
        }


def _runner_from_pilot(pilot: Any) -> WeeklyBackupRunner:
    settings = getattr(pilot, "settings", None)
    repo = getattr(pilot, "repo", None)
    clock = getattr(pilot, "clock", None) or SystemClock()
    if settings is None or repo is None:
        raise BackupError("pilot_not_configured")
    return WeeklyBackupRunner(
        repo=repo,
        api=getattr(pilot, "api", None),
        settings=settings,
        clock=clock,
        source_factory=getattr(pilot, "_open_source", None),
        config=getattr(pilot, "config", None),
    )


async def run_from_pilot(pilot: Any, now: datetime | None = None) -> dict[str, Any]:
    """Run one backup tick using the pilot's existing runtime objects."""
    settings = getattr(pilot, "settings", None)
    repo = getattr(pilot, "repo", None)
    if settings is None or repo is None:
        return {"state": "not_configured"}
    try:
        runner = _runner_from_pilot(pilot)
        return await runner.tick(now, cycle_date=getattr(pilot, "pilot_date", None))
    except Exception as exc:  # noqa: BLE001 - never let backup block the cycle
        log.warning("weekly backup tick failed: %s", type(exc).__name__)
        return {"state": "error", "error": type(exc).__name__}


def schedule_from_pilot(pilot: Any, now: datetime | None = None) -> asyncio.Task:
    """Single background task in the existing loop; no second bot instance."""
    task = getattr(pilot, "_yougile_backup_task", None)
    if isinstance(task, asyncio.Task) and not task.done():
        return task

    async def _worker() -> None:
        try:
            await run_from_pilot(pilot, now)
        except Exception as exc:  # noqa: BLE001
            log.warning("weekly backup background task failed: %s", type(exc).__name__)

    task = asyncio.create_task(_worker())
    with contextlib.suppress(Exception):
        pilot._yougile_backup_task = task
    return task
