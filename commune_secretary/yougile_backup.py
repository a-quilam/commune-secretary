"""Read-only project snapshot collector for existing MCPSource.call_tool.
No networking itself, no company-wide fetch, no writes to YouGile.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path

Call = Callable[[str, dict], dict]

# Token/key shapes prohibited in group-chat copies and outbound backup pieces.
SECRET_VALUE_RE = re.compile(
    r"(?i)(?:bearer\s+[a-z0-9._-]{8,}"
    r"|\b\d{6,12}:[a-z0-9_-]{30,}\b"
    r"|-----begin [a-z ]*private key-----"
    r"|\b(?:token|password|secret|api[_-]?key)\s*[:=]\s*\S{6,})"
)

_PAGE_STABILITY_FIELDS = ("updatedAt", "title", "parentId")


class BackupError(ValueError):
    pass


def now(clock: Callable[[], datetime] | None = None) -> str:
    """ISO-метка времени; время через инжектируемый Clock (правило проекта)."""
    from commune_secretary.clock import SystemClock

    dt = clock() if clock is not None else SystemClock().now()
    return dt.isoformat()


def pages(call: Call, tool: str, args: dict) -> Iterator[dict]:
    cursor = None
    seen = set()
    while True:
        obj = call(tool, {**args, "cursor": cursor})
        if not isinstance(obj, dict) or obj.get("isError") or "nextCursor" not in obj:
            raise BackupError("invalid_response")
        yield obj
        nxt = obj["nextCursor"]
        if nxt is None:
            return
        if not isinstance(nxt, str) or not nxt or nxt in seen:
            raise BackupError("invalid_or_repeated_cursor")
        seen.add(nxt)
        cursor = nxt


def array(obj: dict, key: str) -> list[dict]:
    val = obj.get(key)
    if not isinstance(val, list) or not all(isinstance(x, dict) for x in val):
        raise BackupError("missing_or_invalid_" + key)
    return val


def all_items(
    call: Call, tool: str, args: dict, key: str, *, total_key: str | None = None
) -> list[dict]:
    items = []
    totals = set()
    for page in pages(call, tool, args):
        items.extend(array(page, key))
        if total_key and page.get(total_key) is not None:
            v = page[total_key]
            if type(v) is not int or v < 0:
                raise BackupError("invalid_total")
            totals.add(v)
    if totals and totals != {len(items)}:
        raise BackupError("total_mismatch")
    return items


def require_scope(obj: dict, project: str, board: str | None = None):
    if obj.get("projectId") != project or (board is not None and obj.get("boardId") != board):
        raise BackupError("scope_mismatch")


def get_task(call: Call, uid: str, project: str, board: str) -> dict:
    first = None
    batches = []
    for page in pages(call, "get_task_data", {"id": uid}):
        t = page.get("taskFullInfo")
        if not isinstance(t, dict) or t.get("id") != uid:
            raise BackupError("wrong_task")
        require_scope(t, project, board)
        batch = array(t, "messages")
        if first is None:
            first = dict(t)
        else:
            # Detect changing non-message fields across pagination; don't merge different versions.
            for k in ("title", "description", "columnId", "complete", "archived", "messagesCount"):
                if t.get(k) != first.get(k):
                    raise BackupError("task_changed_during_read")
        batches.append(batch)
    if first is None:
        raise BackupError("empty_task")
    # MCP returns newest page first, within page oldest to newest.
    messages = [m for b in reversed(batches) for m in b]
    n = first.get("messagesCount")
    if type(n) is not int or n != len(messages):
        raise BackupError("message_count_mismatch")
    ids = [str(m["id"]) for m in messages if m.get("id") is not None]
    if len(set(ids)) != len(ids):
        raise BackupError("duplicate_message_id")
    first["messages"] = messages
    return first


def _next_page_cursor(response: dict) -> str | None:
    """Курсор следующего чанка kb_get_page в обеих формах ответа сервера.

    Реальный сервер кладёт offset-курсор внутрь ``page.nextCursor`` для
    больших страниц; пагинированная форма может дублировать его на верхнем
    уровне. Разные непустые курсоры — противоречивый ответ, его не угадываем.
    """
    top = response.get("nextCursor")
    page = response.get("page")
    nested = page.get("nextCursor") if isinstance(page, dict) else None
    if top is not None and nested is not None and top != nested:
        raise BackupError("conflicting_page_cursors")
    return top if top is not None else nested


def get_page(call: Call, uid: str, project: str, board: str) -> dict:
    """Читает страницу KB; поддерживает обе формы ответа сервера.

    Одночастная форма: {page, structuredContent} без nextCursor. Пагинация:
    верхнеуровневый nextCursor и/или page.nextCursor (живая форма больших
    страниц, offset внутри page). Докручиваются оба курсора до null; смена
    stability-полей страницы между чанками — ошибка.
    """
    first = None
    chunks = []
    response = call("kb_get_page", {"id": uid, "cursor": None})
    if not isinstance(response, dict) or response.get("isError"):
        raise BackupError("invalid_response")
    if not isinstance(response.get("page"), dict):
        raise BackupError("invalid_response")
    paginated = "nextCursor" in response or _next_page_cursor(response) is not None
    responses = _iter_page_chunks(call, uid, response) if paginated else iter([response])
    for item in responses:
        p = item.get("page")
        if not isinstance(p, dict) or p.get("id") != uid or not isinstance(p.get("content"), str):
            raise BackupError("wrong_page")
        require_scope(p, project, board)
        if first is None:
            first = dict(p)
        elif any(p.get(k) != first.get(k) for k in _PAGE_STABILITY_FIELDS):
            raise BackupError("page_changed_during_read")
        chunks.append(p["content"])
    if first is None:
        raise BackupError("empty_page")
    first["content"] = "".join(chunks)
    if "nextCursor" in first:
        # Курсор исчерпан этим чтением; висячий курсор в артефакте запрещён.
        first["nextCursor"] = None
    return first


def _iter_page_chunks(call: Call, uid: str, first_response: dict) -> Iterator[dict]:
    """Итератор chunk-ответов kb_get_page: top-level и page.nextCursor."""
    first_page = first_response.get("page")
    if not isinstance(first_page, dict):
        raise BackupError("invalid_response")
    first_stable = tuple(first_page.get(k) for k in _PAGE_STABILITY_FIELDS)
    yield first_response
    cursor = _next_page_cursor(first_response)
    seen: set[str] = set()
    while cursor is not None:
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise BackupError("invalid_or_repeated_cursor")
        seen.add(cursor)
        obj = call("kb_get_page", {"id": uid, "cursor": cursor})
        if not isinstance(obj, dict) or obj.get("isError") or "page" not in obj:
            raise BackupError("invalid_response")
        p = obj.get("page")
        if not isinstance(p, dict):
            raise BackupError("invalid_response")
        if tuple(p.get(k) for k in _PAGE_STABILITY_FIELDS) != first_stable:
            raise BackupError("page_changed_during_read")
        yield obj
        cursor = _next_page_cursor(obj)



def search_args(project: str, board: str, archived: bool) -> dict:
    result = dict.fromkeys(
        (
            "columnId",
            "assignedUserIds",
            "stickerId",
            "stickerState",
            "deadlineFrom",
            "deadlineTo",
            "createdFrom",
            "createdTo",
            "complete",
            "titleContains",
            "sortBy",
            "sortOrder",
        )
    )
    return {**result, "projectId": project, "boardId": board, "archived": archived}


def collect(
    call: Call,
    *,
    project_id: str,
    cycle_date: str,
    history_start: str,
    history_end: str,
    phase: str,
    clock: Callable[[], str] = now,
) -> dict:
    """Full visible project state, scoped history interval, explicit partial manifest.

    Retain successfully read entities even on per-item error. Retry failed reads
    in the caller, with the existing transport policy. No synthetic empty success.
    """
    errors: list[dict] = []
    data = {
        "schema": "horsec.yougile.backup/v1",
        "project_id": project_id,
        "cycle_date": cycle_date,
        "phase": phase,
        "capture_started": clock(),
        "capture_finished": None,
        "history_range": {"start": history_start, "end": history_end},
        "project": None,
        "boards": [],
        "errors": errors,
        "limitations": [
            "not_atomic",
            "api_visible_entities_only",
            "binary_attachments_not_included",
            "history_only_requested_interval",
            "deleted_entities_may_be_unavailable",
            "not_native_restore_export",
        ],
    }

    def fail(stage, uid, exc):
        # Never put arbitrary exception strings (potential secrets) in attachment.
        errors.append(
            {
                "stage": stage,
                "entity": uid,
                "code": str(exc) if isinstance(exc, BackupError) else type(exc).__name__,
            }
        )

    try:
        projects = all_items(
            call,
            "get_project_tree",
            {"id": project_id, "projectState": "all"},
            "projects",
            total_key="totalProjects",
        )
        if len(projects) != 1 or projects[0].get("id") != project_id:
            raise BackupError("wrong_project")
        data["project"] = projects[0]
        board_list = array(projects[0], "boards")
        if len({b.get("id") for b in board_list}) != len(board_list):
            raise BackupError("duplicate_board")
    except Exception as exc:
        fail("project", project_id, exc)
        board_list = []
    for board in board_list:
        bid = board.get("id")
        if not isinstance(bid, str) or not bid:
            fail("board", None, BackupError("missing_board_id"))
            continue
        out = {
            "board": board,
            "tasks": [],
            "pages": [],
            "stickers": [],
            "events": [],
            "task_inventory": [],
            "page_inventory": [],
        }
        data["boards"].append(out)
        if board.get("type") == "knowledgeBase":
            try:
                out["page_inventory"] = all_items(
                    call,
                    "kb_list_pages",
                    {"boardId": bid, "parentId": None, "q": None},
                    "pages",
                    total_key="totalPages",
                )
            except Exception as exc:
                fail("page_inventory", bid, exc)
            seen = set()
            for item in out["page_inventory"]:
                uid = item.get("id")
                try:
                    if not uid or uid in seen or item.get("boardId") != bid:
                        raise BackupError("invalid_page_inventory")
                    seen.add(uid)
                    out["pages"].append(get_page(call, uid, project_id, bid))
                except Exception as exc:
                    fail("page", uid, exc)
        else:
            seen = set()
            for archived in (False, True):
                try:
                    items = all_items(
                        call,
                        "search_tasks",
                        search_args(project_id, bid, archived),
                        "items",
                        total_key="totalItems",
                    )
                    for item in items:
                        uid = item.get("id")
                        try:
                            require_scope(item, project_id, bid)
                            if not uid or uid in seen or item.get("archived") is not archived:
                                raise BackupError("invalid_task_inventory")
                            seen.add(uid)
                            out["task_inventory"].append(item)
                            out["tasks"].append(get_task(call, uid, project_id, bid))
                        except Exception as exc:
                            fail("task", uid, exc)
                except Exception as exc:
                    fail("task_inventory", bid, exc)
            try:
                out["stickers"] = all_items(
                    call,
                    "list_stickers",
                    {"id": bid},
                    "availableStickers",
                    total_key="totalStickers",
                )
            except Exception as exc:
                fail("stickers", bid, exc)
        try:
            out["events"] = all_items(
                call,
                "get_event_history",
                {
                    "start": history_start,
                    "end": history_end,
                    "filters": {"located": [bid], "action": None, "createdBy": None},
                },
                "events",
            )
        except Exception as exc:
            fail("events", bid, exc)
    data["capture_finished"] = clock()
    data["complete_for_requested_scope"] = not errors
    return data


# Group copy: retain task and page content but omit private account metadata and
# never include arbitrary transport envelopes or credentials. ACL verification
# is an integration prerequisite, not something this sanitizer can prove.
_PRIVATE_KEYS = {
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
    "apikey",
    "bot_token",
    "api_key",
}


def _scrub(obj):
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items() if k.lower() not in _PRIVATE_KEYS}
    return obj


def group_copy(snapshot: dict, *, allowed_board_ids: set[str]) -> dict:
    """Only boards explicitly established as visible to the destination audience.
    Not a DLP engine: integration must check sensitive free text and file URLs.
    """
    result = _scrub(snapshot)
    all_ids = {b["board"]["id"] for b in result["boards"]}
    if not allowed_board_ids <= all_ids:
        raise BackupError("unknown_allowed_board")
    result["boards"] = [b for b in result["boards"] if b["board"]["id"] in allowed_board_ids]
    if result["project"]:
        result["project"]["boards"] = [
            b for b in result["project"]["boards"] if b["id"] in allowed_board_ids
        ]
    # Error entries may reference restricted entities; expose only counts.
    result["error_count"] = len(result.pop("errors", []))
    result["excluded_board_count"] = len(all_ids - allowed_board_ids)
    result["complete_for_requested_scope"] = (
        snapshot["complete_for_requested_scope"] and allowed_board_ids == all_ids
    )
    result["limitations"] = [*result["limitations"], "group_copy_metadata_redacted"]
    return result


def encode(snapshot: dict) -> bytes:
    return (
        json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")


def atomic_write(path: Path, payload: dict) -> str:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = encode(payload)
    fd, tmp = tempfile.mkstemp(prefix=".backup-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        dirfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return hashlib.sha256(raw).hexdigest()
