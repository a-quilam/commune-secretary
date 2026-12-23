"""Independent durable delivery of the weekly YouGile JSON backup.

The backup document is delivered with a separate ``sendDocument`` call right
after the Rich protocol.  Its durable state machine lives in the same
``yougile_delivery`` table as the protocol, but has its own ``kind='backup'``
and its own action keys (``yougile:<cycle>:backup:<chat>:<thread>...``).  It
never resumes or reuses protocol/Rich keys.

Guarantees:
* bytes and SHA-256 are fixed and persisted before any network call;
* on retry the bytes are read from disk and verified against the ledger hash;
* only ``prepared`` rows (a 429 retry) are ever claimed again;
* ambiguous outcome (timeout, transport error, 5xx, broken response) becomes
  ``delivery_unknown`` and is never retried automatically;
* if the Bot API document limit is exceeded, the full local backup stays
  intact and the Telegram delivery is a set of valid JSON parts plus a JSON
  manifest that describes deterministic reassembly.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from .storage import Repo
from .yougile_backup import SECRET_VALUE_RE, BackupError, encode

KIND = "backup"
DEFAULT_MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
MAX_ATTEMPTS = 3
STALE_SENDING_SECONDS = 120
MANIFEST_SCHEMA = "horsec.yougile.backup.part.manifest/v1"
PART_SCHEMA = "horsec.yougile.backup.part/v1"
CAPTION_PREFIX = "Резервная копия YouGile"


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def backup_caption(backup_date: date | str) -> str:
    day = date.fromisoformat(backup_date) if isinstance(backup_date, str) else backup_date
    return f"{CAPTION_PREFIX} · {day.strftime('%d.%m.%Y')}"


def backup_action_key(cycle_date: str, chat_id: int, thread_id: int | None) -> str:
    """Root key for the weekly backup delivery (independent from protocol keys)."""
    return f"yougile:{cycle_date}:backup:{chat_id}:{thread_id}"


def piece_action_key(root: str, piece: dict[str, Any]) -> str:
    role = piece.get("role")
    if role == "backup":
        return root
    if role == "manifest":
        return f"{root}:manifest"
    part = int(piece["part"])
    parts = int(piece["parts"])
    return f"{root}:part:{part}:{parts}"


def protocol_message_id(
    repo: Repo, cycle_date: str, chat_id: int, thread_id: int | None
) -> int | None:
    """Message id of the already delivered Rich protocol (first part/fallback)."""
    base = f"yougile:{cycle_date}:protocol:{chat_id}:{thread_id}"
    rows = repo.conn.execute(
        "SELECT action_key, message_id FROM yougile_delivery"
        " WHERE cycle_date=? AND kind='protocol' AND state='delivered'"
        " AND message_id IS NOT NULL"
        " AND (action_key=? OR action_key LIKE ? OR action_key=?)"
        " ORDER BY CASE WHEN action_key=? THEN 0"
        " WHEN action_key LIKE ? THEN 1 ELSE 2 END, action_key",
        (
            cycle_date,
            base,
            base + ":part:1:%",
            base + ":fallback",
            base,
            base + ":part:1:%",
        ),
    ).fetchall()
    for row in rows:
        mid = row["message_id"]
        if isinstance(mid, int):
            return mid
    return None


def _envelope(
    cycle_date: str,
    full_sha: str,
    part: int,
    parts: int,
    data: str,
) -> dict[str, Any]:
    return {
        "schema": PART_SCHEMA,
        "cycle_date": cycle_date,
        "backup_sha256": full_sha,
        "part": part,
        "parts": parts,
        "encoding": "utf-8-json-text",
        "reassemble": (
            "concatenate data strings in part order, encode UTF-8, "
            "verify sha256 equals backup_sha256"
        ),
        "data": data,
    }


def _max_chunk_chars(
    text: str, cycle_date: str, full_sha: str, part: int, max_bytes: int
) -> int:
    """Largest prefix of text whose part envelope fits into max_bytes."""
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        raw = encode(_envelope(cycle_date, full_sha, part, 999999, text[:mid]))
        if len(raw) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return lo


def pieces_for_raw(
    cycle_date: str, raw: bytes, *, max_bytes: int = DEFAULT_MAX_DOCUMENT_BYTES
) -> list[dict[str, Any]]:
    """Turn stable backup bytes into one or more valid JSON documents."""
    if max_bytes <= 0:
        raise BackupError("invalid_max_document_bytes")
    full_sha = sha256_bytes(raw)
    single_name = f"yougile-backup-{cycle_date}.json"
    if len(raw) <= max_bytes:
        return [
            {
                "role": "backup",
                "part": None,
                "parts": None,
                "filename": single_name,
                "raw": raw,
                "sha256": full_sha,
                "size": len(raw),
            }
        ]
    text = raw.decode("utf-8")
    if not text:
        raise BackupError("empty_backup")
    chunks: list[str] = []
    pos = 0
    part_no = 1
    while pos < len(text):
        size = _max_chunk_chars(
            text[pos:], cycle_date, full_sha, part_no, max_bytes
        )
        if size <= 0:
            raise BackupError("backup_part_does_not_fit_limit")
        chunks.append(text[pos : pos + size])
        pos += size
        part_no += 1
    total = len(chunks)
    pieces: list[dict[str, Any]] = []
    part_index: list[dict[str, Any]] = []
    for i, chunk in enumerate(chunks, start=1):
        filename = f"yougile-backup-{cycle_date}.part-{i:02d}-of-{total:02d}.json"
        part_raw = encode(_envelope(cycle_date, full_sha, i, total, chunk))
        if len(part_raw) > max_bytes:
            raise BackupError("backup_part_does_not_fit_limit")
        sha = sha256_bytes(part_raw)
        pieces.append(
            {
                "role": "part",
                "part": i,
                "parts": total,
                "filename": filename,
                "raw": part_raw,
                "sha256": sha,
                "size": len(part_raw),
            }
        )
        part_index.append(
            {"part": i, "filename": filename, "sha256": sha, "size": len(part_raw)}
        )
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "cycle_date": cycle_date,
        "backup_filename": single_name,
        "backup_sha256": full_sha,
        "backup_size": len(raw),
        "parts_count": total,
        "parts": part_index,
        "reassembly": (
            "decode each part JSON (UTF-8), concatenate its 'data' field in "
            "part order, encode UTF-8, verify sha256 equals backup_sha256; "
            "the local full backup file is kept unchanged"
        ),
    }
    manifest_raw = encode(manifest)
    if len(manifest_raw) > max_bytes:
        raise BackupError("backup_manifest_does_not_fit_limit")
    pieces.append(
        {
            "role": "manifest",
            "part": None,
            "parts": total,
            "filename": f"yougile-backup-{cycle_date}.manifest.json",
            "raw": manifest_raw,
            "sha256": sha256_bytes(manifest_raw),
            "size": len(manifest_raw),
        }
    )
    return pieces


def pieces_for_snapshot(
    snapshot: dict[str, Any],
    cycle_date: str,
    *,
    max_bytes: int = DEFAULT_MAX_DOCUMENT_BYTES,
) -> list[dict[str, Any]]:
    return pieces_for_raw(cycle_date, encode(snapshot), max_bytes=max_bytes)


def reassemble_parts(parts: list[dict[str, Any] | bytes | str]) -> bytes:
    """Validate JSON parts and concatenate their data fields in part order."""
    decoded: list[dict[str, Any]] = []
    for item in parts:
        if isinstance(item, bytes):
            obj = encode_loads(item)
        elif isinstance(item, str):
            obj = encode_loads(item.encode("utf-8"))
        else:
            obj = item
        if not isinstance(obj, dict) or obj.get("schema") != PART_SCHEMA:
            raise BackupError("invalid_backup_part")
        decoded.append(obj)
    decoded.sort(key=lambda p: int(p.get("part", 0)))
    total = decoded[0].get("parts") if decoded else None
    if total != len(decoded) or [int(p["part"]) for p in decoded] != list(
        range(1, len(decoded) + 1)
    ):
        raise BackupError("backup_parts_incomplete")
    expected = decoded[0].get("backup_sha256")
    if any(p.get("backup_sha256") != expected for p in decoded):
        raise BackupError("backup_parts_hash_mismatch")
    raw = "".join(str(p.get("data") or "") for p in decoded).encode("utf-8")
    if sha256_bytes(raw) != expected:
        raise BackupError("backup_reassembly_hash_mismatch")
    return raw


def encode_loads(raw: bytes) -> Any:
    import json

    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise BackupError("invalid_json") from exc


def _py_iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _aware(dt: datetime) -> datetime:
    from datetime import UTC

    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def _pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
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


def _classify_error(exc: BaseException) -> tuple[str, int | None]:
    status = getattr(exc, "status", None)
    if not isinstance(status, int):
        status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = None
    return ("http", status)


def _retry_after_seconds(exc: BaseException) -> int:
    val = getattr(exc, "retry_after", None)
    if val is None:
        val = getattr(exc, "retryAfter", None)
    if isinstance(val, (int, float)) and val > 0:
        return int(val)
    return 30


def _resolve_now(now: datetime | Callable[[], datetime]) -> datetime:
    """Allow a callable clock so retry/not_before math sees the handling instant."""
    value = now() if callable(now) else now
    if not isinstance(value, datetime):
        raise BackupError("invalid_now")
    return _aware(value)


def _secret_in_bytes(data: bytes) -> bool:
    return bool(SECRET_VALUE_RE.search(data.decode("utf-8", errors="replace")))


class BackupDelivery:
    """Durable ``sendDocument`` state machine for one weekly backup."""

    def __init__(
        self,
        repo: Repo,
        api: Any,
        *,
        max_attempts: int = MAX_ATTEMPTS,
        stale_seconds: int = STALE_SENDING_SECONDS,
    ):
        self.repo = repo
        self.api = api
        self.max_attempts = max_attempts
        self.stale_seconds = stale_seconds

    # ==== ledger helpers ====
    def _existing_keys(self, cycle_date: str, root: str) -> set[str]:
        rows = self.repo.conn.execute(
            "SELECT action_key FROM yougile_delivery WHERE cycle_date=?"
            " AND kind=? AND (action_key=? OR action_key LIKE ?)",
            (cycle_date, KIND, root, root + ":%"),
        ).fetchall()
        return {r["action_key"] for r in rows}

    def ensure_plan(
        self,
        *,
        cycle_date: str,
        chat_id: int,
        thread_id: int | None,
        pieces: list[dict[str, Any]],
        now: datetime,
    ) -> list[str]:
        root = backup_action_key(cycle_date, chat_id, thread_id)
        planned = [(piece_action_key(root, p), p["sha256"]) for p in pieces]
        keys = {k for k, _ in planned}
        now_iso = _py_iso(now)
        with self.repo.tx() as c:
            existing = {
                r["action_key"]: r["payload_hash"]
                for r in c.execute(
                    "SELECT action_key, payload_hash FROM yougile_delivery"
                    " WHERE cycle_date=? AND kind=? AND (action_key=? OR action_key LIKE ?)",
                    (cycle_date, KIND, root, root + ":%"),
                ).fetchall()
            }
            if existing and set(existing) != keys:
                raise BackupError("backup_plan_changed")
            for key, digest in planned:
                if key in existing:
                    if existing[key] != digest:
                        raise BackupError("backup_plan_hash_mismatch")
                    continue
                c.execute(
                    "INSERT OR IGNORE INTO yougile_delivery"
                    "(action_key, cycle_date, kind, state, payload_hash, created_at, updated_at)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (key, cycle_date, KIND, "prepared", digest, now_iso, now_iso),
                )
        return [k for k, _ in planned]

    def recover_stale(
        self,
        *,
        cycle_date: str,
        now: datetime,
        stale_seconds: int | None = None,
    ) -> int:
        """Mark dead/stale own-kind ``sending`` rows as delivery_unknown."""
        limit = self.stale_seconds if stale_seconds is None else stale_seconds
        rows = self.repo.conn.execute(
            "SELECT action_key, owner_pid, updated_at FROM yougile_delivery"
            " WHERE cycle_date=? AND kind=? AND state='sending'",
            (cycle_date, KIND),
        ).fetchall()
        changed = 0
        now_aware = _aware(now)
        with self.repo.tx() as c:
            for row in rows:
                pid_alive = _pid_alive(row["owner_pid"])
                updated = _parse_iso(str(row["updated_at"] or ""))
                stale = True
                if limit is not None and updated is not None:
                    stale = (now_aware - _aware(updated)) >= timedelta(seconds=limit)
                if pid_alive and not stale:
                    continue
                cur = c.execute(
                    "UPDATE yougile_delivery SET state='delivery_unknown', last_error=?,"
                    " owner_pid=NULL, updated_at=?"
                    " WHERE action_key=? AND state='sending'",
                    ("sending_recovered", _py_iso(now), row["action_key"]),
                )
                changed += cur.rowcount
        return changed

    def summary(self, *, cycle_date: str, chat_id: int, thread_id: int | None) -> dict[str, Any]:
        root = backup_action_key(cycle_date, chat_id, thread_id)
        rows = self.repo.conn.execute(
            "SELECT action_key, state FROM yougile_delivery"
            " WHERE cycle_date=? AND kind=? AND (action_key=? OR action_key LIKE ?)",
            (cycle_date, KIND, root, root + ":%"),
        ).fetchall()
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["state"]] = counts.get(row["state"], 0) + 1
        total = len(rows)
        if total == 0:
            overall = "not_planned"
        elif counts.get("delivery_unknown"):
            overall = "delivery_unknown"
        elif counts.get("prepared") or counts.get("sending"):
            overall = "retry"
        elif counts.get("not_delivered"):
            overall = "not_delivered"
        elif counts.get("delivered") == total:
            overall = "delivered"
        else:
            overall = "not_delivered"
        return {"state": overall, "total": total, **counts}

    # ==== state transitions ====
    def _finish(
        self,
        key: str,
        state: str,
        now: datetime,
        *,
        message_id: int | None = None,
        error: str | None = None,
    ) -> None:
        sets = ["state=?", "updated_at=?", "owner_pid=NULL", "last_error=?"]
        args: list[Any] = [state, _py_iso(now), error]
        if message_id is not None:
            sets.append("message_id=?")
            args.append(message_id)
        if state == "delivered":
            sets.append("sent_at=?")
            args.append(_py_iso(now))
        args.append(key)
        with self.repo.tx() as c:
            c.execute(
                "UPDATE yougile_delivery SET " + ", ".join(sets) + " WHERE action_key=?",
                tuple(args),
            )

    async def deliver(
        self,
        *,
        cycle_date: str,
        chat_id: int,
        thread_id: int | None,
        pieces: list[dict[str, Any]],
        caption: str,
        now: datetime | Callable[[], datetime],
        deadline: datetime | None = None,
    ) -> dict[str, Any]:
        """Deliver only still-undelivered safe pieces; never retries ambiguity."""
        root = backup_action_key(cycle_date, chat_id, thread_id)
        protocol_mid = protocol_message_id(self.repo, cycle_date, chat_id, thread_id)
        for piece in pieces:
            current = _resolve_now(now)
            key = piece_action_key(root, piece)
            row = self.repo.conn.execute(
                "SELECT state, payload_hash, attempts, not_before, message_id"
                " FROM yougile_delivery WHERE action_key=?",
                (key,),
            ).fetchone()
            if row is None:
                # Plan must be created before delivery; never send unledgered bytes.
                continue
            state = row["state"]
            if state != "prepared":
                continue
            if row["payload_hash"] != piece["sha256"]:
                self._finish(key, "not_delivered", current, error="payload_hash_mismatch")
                continue
            not_before = _parse_iso(str(row["not_before"] or "")) if row["not_before"] else None
            if not_before is not None and _aware(not_before) > _aware(current):
                continue
            if deadline is not None and _aware(current) >= _aware(deadline):
                self._finish(key, "not_delivered", current, error="delivery_deadline")
                continue
            # safe_group_copy semantics: only group chats receive the private backup.
            if not isinstance(chat_id, int) or chat_id >= 0:
                self._finish(key, "not_delivered", current, error="recipient_not_group_chat")
                continue
            path = Path(str(piece.get("path") or ""))
            try:
                data = path.read_bytes()
            except OSError:
                self._finish(key, "not_delivered", current, error="missing_payload_file")
                continue
            if sha256_bytes(data) != piece["sha256"]:
                self._finish(key, "not_delivered", current, error="payload_bytes_changed")
                continue
            # Never send token/key material into a group even if bytes are valid.
            if _secret_in_bytes(data):
                self._finish(key, "not_delivered", current, error="secret_value_in_group_copy")
                continue
            with self.repo.tx() as c:
                cur = c.execute(
                    "UPDATE yougile_delivery SET state='sending', attempts=attempts+1,"
                    " owner_pid=?, updated_at=?, last_error=NULL, not_before=NULL"
                    " WHERE action_key=? AND state='prepared'",
                    (os.getpid(), _py_iso(current), key),
                )
                claimed = cur.rowcount == 1
                attempts_row = c.execute(
                    "SELECT attempts FROM yougile_delivery WHERE action_key=?", (key,)
                ).fetchone()
                attempts = int(attempts_row["attempts"]) if attempts_row else 1
            if not claimed:
                continue
            if self.api is None:
                self._finish(key, "not_delivered", current, error="no_telegram_api")
                continue
            extra: dict[str, Any] = {}
            if protocol_mid is not None:
                extra["reply_to_message_id"] = protocol_mid
            try:
                response = await self.api.send_document(
                    int(chat_id),
                    data,
                    filename=piece["filename"],
                    caption=caption,
                    message_thread_id=thread_id,
                    **extra,
                )
            except Exception as exc:  # noqa: BLE001 - transport errors are classified below
                self._on_send_error(key, exc, now, attempts)
                continue
            mid = response.get("message_id") if isinstance(response, dict) else None
            if isinstance(mid, int):
                self._finish(key, "delivered", _resolve_now(now), message_id=mid)
            else:
                self._finish(
                    key, "delivery_unknown", _resolve_now(now), error="missing_message_id"
                )
        return self.summary(cycle_date=cycle_date, chat_id=chat_id, thread_id=thread_id)

    def _on_send_error(
        self,
        key: str,
        exc: BaseException,
        now: datetime | Callable[[], datetime],
        attempts: int,
    ) -> None:
        at = _resolve_now(now)
        _, status = _classify_error(exc)
        if status == 429:
            if attempts >= self.max_attempts:
                self._finish(key, "not_delivered", at, error="rate_limited")
                return
            delay = _retry_after_seconds(exc)
            next_at = at + timedelta(seconds=delay)
            with self.repo.tx() as c:
                c.execute(
                    "UPDATE yougile_delivery SET state='prepared', owner_pid=NULL,"
                    " not_before=?, last_error=?, updated_at=? WHERE action_key=? AND state='sending'",
                    (_py_iso(next_at), "rate_limited", _py_iso(at), key),
                )
            return
        if status is not None and 400 <= status < 500 and status != 408:
            code = f"http_{status}"
            self._finish(key, "not_delivered", at, error=code)
            return
        # 5xx, 408, timeout, connection error, unknown exception: outcome is
        # ambiguous, therefore never retry automatically.
        code = f"http_{status}" if status is not None else type(exc).__name__
        self._finish(key, "delivery_unknown", at, error=code)
