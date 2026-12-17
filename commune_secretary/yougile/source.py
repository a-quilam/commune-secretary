"""Универсальный интерфейс источника YouGile (ТЗ §10).

Логические операции чтения, независимые от транспорта. Три реализации:
MCPSource (реальные данные, сеть), SnapshotSource (сохранённые JSON-снимки),
фикстурные источники тестов. Все методы учитывают пагинацию, различают ошибки
(ТЗ §10.2) и не выдают частичные данные за полные.

Аргументы Result-объектов: данные + флаг completeness. Полный набор = все
страницы прочитаны и все объекты получены.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timezone
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from .errors import (
    AuthRequiredError,
    PaginationIncompleteError,
    PermissionDeniedError,
    RateLimitedError,
    SourceError,
    SourceTimeoutError,
    SourceUnavailableError,
)
from .models import BoardEvent, EventType, MeetingPage, Task

MAX_PAGES = 50  # разумный предел страниц пагинации (ТЗ §10.1)

# События не-карточечных сущностей (Y5-fix): changedObjectId — UUID чужой
# сущности (пользователь/проект), task_uuid не присваивается.
NON_TASK_CHANGE_TYPES = frozenset({"users", "add-user-to-project", "string"})


@dataclass
class Result:
    """Результат операции чтения: данные + сведения о полноте."""

    items: list = field(default_factory=list)
    complete: bool = True
    errors: list = field(default_factory=list)  # неполные/ошибочные объекты
    raw_pages: list = field(default_factory=list)  # сырые ответы страниц (для снимка)

    @property
    def errors_by_id(self) -> dict[str, Exception]:
        return {getattr(e, "item_id", "") or f"#{i}": e for i, e in enumerate(self.errors)}


class YouGileSource(Protocol):
    """Контракт источника данных (ТЗ §10 — иллюстрация, не сигнатуры)."""

    def get_project_structure(self) -> dict: ...
    def list_meeting_pages(self) -> Result: ...
    def get_meeting_page(self, page_uuid: str) -> MeetingPage: ...
    def get_board_events(
        self, board_uuid: str, since: datetime | None = None, until: datetime | None = None
    ) -> Result: ...
    def get_task_history(self, task_uuid: str) -> Result: ...
    def get_task(self, task_uuid: str) -> Task: ...
    def list_open_tasks(self) -> Result: ...
    def list_stickers(self) -> Result: ...


@dataclass
class RetryPolicy:
    """Ограниченные повторные попытки с backoff (ТЗ §10.3)."""

    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 8.0
    respect_retry_after: bool = True
    sleep: Callable[[float], None] = time.sleep  # инжектируется в тестах

    def backoff(self, attempt: int) -> float:
        d = min(self.base_delay * (2 ** (attempt - 1)), self.max_delay)
        return d

    def retryable(self, err: SourceError) -> bool:
        """Повторять только преходящие ошибки.

        Права/схема/авторизация не повторяются (ТЗ §10.3).
        """
        return isinstance(err, (SourceUnavailableError, SourceTimeoutError, RateLimitedError))


def classify_http_error(
    status: int, body: str | None, retry_after: str | None = None
) -> SourceError:
    """Отобразить HTTP-ответ источника на иерархию ошибок (ТЗ §10.2).

    Секреты и содержимое тела не включаются в сообщение (короткий код).
    """
    if status == 401:
        return AuthRequiredError(f"source returned {status}")
    if status == 403:
        return PermissionDeniedError(f"source returned {status}")
    if status == 429:
        ra: float | None = None
        if retry_after:
            try:
                ra = float(retry_after)
            except ValueError:
                ra = None
        return RateLimitedError(f"source returned {status}", retry_after=ra)
    if 500 <= status <= 599:
        return SourceUnavailableError(f"source returned {status}")
    return SourceError(f"source returned {status}")


def paginate(
    fetch_page: Callable[[str | None], tuple[list[dict], str | None, dict]],
    *,
    max_pages: int = MAX_PAGES,
    on_page: Callable[[dict], None] | None = None,
    seen_ids: set[str] | None = None,
    id_field: str = "event_id",
) -> tuple[list[dict], list[dict], bool]:
    """Обход пагинации с обработкой краевых случаев (ТЗ §10.1).

    fetch_page(cursor) -> (items, next_cursor, raw_page_dict).
    Обрабатывает: пустую страницу, повторяющийся cursor, повреждённый cursor,
    дубликаты событий на границах страниц, превышение лимита страниц.
    Дубликаты (повторные записи одной карточки) отбрасываются по id_field,
    но сырые страницы сохраняются целиком для снимка.

    Возвращает (items, raw_pages, complete). complete=False — частичный набор,
    который никогда не выдаётся за полный.
    """
    items: list[dict] = []
    raw_pages: list[dict] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    complete = True
    if seen_ids is None:
        seen_ids = set()

    for _ in range(max_pages):
        try:
            page_items, next_cursor, raw = fetch_page(cursor)
        except CursorDamaged:
            complete = False
            break
        raw_pages.append(raw)
        if on_page is not None:
            on_page(raw)
        for it in page_items:
            eid = str(it.get(id_field) or "")
            if eid:
                if eid in seen_ids:
                    continue  # дубликат события на границе страниц
                seen_ids.add(eid)
            items.append(it)
        if next_cursor is None or next_cursor == "":
            return items, raw_pages, True
        if next_cursor in seen_cursors:
            # повторяющийся cursor — пагинация не завершается корректно
            complete = False
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    else:
        # лимит страниц исчерпан при наличии непустого cursor
        complete = False
    if not complete:
        raise PaginationIncompleteError(
            "pagination did not complete within limits",
            pages_read=len(raw_pages),
            last_cursor=cursor,
        )
    return items, raw_pages, True


class CursorDamaged(Exception):
    """Внутренний сигнал повреждённого cursor для paginate()."""


def parse_cursor_int(cursor: str | None) -> int | None:
    """Разбор числового cursor; повреждённый -> CursorDamaged.

    Используется адаптерами, чей источник пагинирует по offset/num.
    """
    if cursor is None or cursor == "":
        return None
    try:
        return int(cursor)
    except (TypeError, ValueError):
        raise CursorDamaged(f"cursor is damaged: {cursor!r}") from None


def _json_slice(value: Any) -> Any:
    """Урезание значения для диагностических сообщений без секретов."""
    s = repr(value)
    return s[:200]


def _resolve_tz(spec: str) -> Any:
    """Зона по имени IANA либо фиксированному смещению («+03:00»); иначе None."""
    try:
        return ZoneInfo(spec)
    except (KeyError, ValueError):
        try:
            off = datetime.fromisoformat(f"2000-01-01T00:00:00{spec}").utcoffset()
        except ValueError:
            return None
        return timezone(off) if off is not None else None


class BaseSource:
    """Общая логика источников: retry-обёртка над операциями.

    Подклассы реализуют *_raw операции; public-методы добавляют ограниченные
    повторные попытки для преходящих ошибок (ТЗ §10.3).
    """

    def __init__(self, retry: RetryPolicy | None = None):
        self.retry = retry or RetryPolicy(max_attempts=1, sleep=lambda s: None)

    def _with_retry(self, op: Callable[[], Any]) -> Any:
        attempt = 0
        while True:
            try:
                return op()
            except SourceError as e:
                attempt += 1
                if attempt >= self.retry.max_attempts or not self.retry.retryable(e):
                    raise
                delay = self.retry.backoff(attempt)
                if (
                    isinstance(e, RateLimitedError)
                    and e.retry_after
                    and self.retry.respect_retry_after
                ):
                    # Retry-After уважается, но ограничен max_delay политики:
                    # иначе сервер с Retry-After: 3600 усыпит CLI на час (§10.3).
                    delay = min(max(delay, e.retry_after), self.retry.max_delay)
                self.retry.sleep(delay)
            except Exception:
                raise


def normalize_event(raw: dict, source_name: str) -> BoardEvent:
    """Нормализация сырого события в BoardEvent (ТЗ §16.1).

    Выделяет известные поля; неизвестные остаются None; тип события
    определяется по явным признакам, без догадок. Отсутствующие данные не
    заполняются вымышленными значениями.
    """

    def _ts(v: Any) -> datetime | None:
        if not v:
            return None
        if isinstance(v, datetime):
            return v if v.tzinfo else v.replace(tzinfo=UTC)
        if isinstance(v, (int, float)):
            # Unix-время: миллисекунды (реальная форма YouGile) либо секунды.
            ts = float(v)
            if ts >= 1e11:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, tz=UTC)
        s = str(v)
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None

    ev = BoardEvent(source=source_name, raw_event=raw)
    ev.event_id = raw.get("id") or raw.get("event_id") or raw.get("eventId")
    ev.timestamp = _ts(raw.get("timestamp") or raw.get("time") or raw.get("ts"))

    # task linkage: uuid и публичный id различаются (ТЗ Y3). События
    # не-карточечных сущностей (users и т.п.) не ссылаются на задачу (Y5-fix).
    etype_raw = (
        raw.get("type") or raw.get("eventType") or raw.get("changeType") or raw.get("action")
    )
    key = str(etype_raw or "").strip().lower()
    task = raw.get("task")
    if not isinstance(task, dict):
        task = {}
    if key in NON_TASK_CHANGE_TYPES:
        ev.task_uuid = None
        ev.task_public_id = None
    else:
        uuid_like = task.get("id") or raw.get("changedObjectId")
        ev.task_uuid = uuid_like or raw.get("taskId") or raw.get("task_uuid")
        ev.task_public_id = None
        if uuid_like:
            # taskId в реальной форме — публичный id карточки (RNDM-XXX)
            ev.task_public_id = task.get("publicId") or raw.get("taskId")
        else:
            ev.task_public_id = task.get("publicId") or raw.get("taskPublicId")

    # columns: только UUID; названия колонок из changes[] не подставляются
    prev_col = (
        raw.get("previousColumnId")
        or raw.get("fromColumnId")
        or (raw.get("columnFromId") if isinstance(raw, dict) else None)
    )
    new_col = (
        raw.get("newColumnId")
        or raw.get("toColumnId")
        or (raw.get("columnToId") if isinstance(raw, dict) else None)
    )

    def _as_str(v: Any) -> str | None:
        if v is None:
            return None
        if isinstance(v, (list, tuple)):
            return ",".join(str(x) for x in v)
        return str(v)

    # normalize known action names to EventType
    mapping = {
        "task_created": EventType.TASK_CREATED,
        "created": EventType.TASK_CREATED,
        "add": EventType.TASK_CREATED,  # реальная форма YouGile (changeType)
        "task_renamed": EventType.TASK_RENAMED,
        "renamed": EventType.TASK_RENAMED,
        "rename": EventType.TASK_RENAMED,  # реальная форма
        "title_changed": EventType.TASK_RENAMED,
        "task_moved": EventType.TASK_MOVED,
        "moved": EventType.TASK_MOVED,
        "move": EventType.TASK_MOVED,  # реальная форма
        "column_changed": EventType.TASK_MOVED,
        "task_assignees_changed": EventType.TASK_ASSIGNEES_CHANGED,
        "assignees_changed": EventType.TASK_ASSIGNEES_CHANGED,
        "assigned": EventType.TASK_ASSIGNEES_CHANGED,
        "executor": EventType.TASK_ASSIGNEES_CHANGED,  # реальная форма
        "task_sticker_changed": EventType.TASK_STICKER_CHANGED,
        "sticker_changed": EventType.TASK_STICKER_CHANGED,
        "task_deadline_changed": EventType.TASK_DEADLINE_CHANGED,
        "deadline_changed": EventType.TASK_DEADLINE_CHANGED,
        "task_completed": EventType.TASK_COMPLETED,
        "completed": EventType.TASK_COMPLETED,
        "marked_as_completed": EventType.TASK_COMPLETED,
        "done": EventType.TASK_COMPLETED,  # реальная форма
        "task_uncompleted": EventType.TASK_UNCOMPLETED,
        "uncompleted": EventType.TASK_UNCOMPLETED,
        "undone": EventType.TASK_UNCOMPLETED,  # реальная форма
        "task_archived": EventType.TASK_ARCHIVED,
        "archived": EventType.TASK_ARCHIVED,
        "task_restored": EventType.TASK_RESTORED,
        "restored": EventType.TASK_RESTORED,
        "unarchived": EventType.TASK_RESTORED,
        "task_deleted": EventType.TASK_DELETED,
        "deleted": EventType.TASK_DELETED,
        "delete": EventType.TASK_DELETED,  # реальная форма
        "task_description_changed": EventType.TASK_DESCRIPTION_CHANGED,
        "description_changed": EventType.TASK_DESCRIPTION_CHANGED,
        "comment_added": EventType.TASK_COMMENT_ADDED,
        "comment": EventType.TASK_COMMENT_ADDED,
        "message_added": EventType.TASK_COMMENT_ADDED,
    }
    if key and key in mapping:
        ev.event_type = mapping[key]
    elif prev_col is not None and new_col is not None:
        ev.event_type = EventType.TASK_MOVED
    elif etype_raw:
        ev.event_type = EventType.UNKNOWN

    # move: id-колонки — только UUID из content.rawEvent.from/to (ТЗ Y3);
    # названия колонок из changes[] в id-поля не подставляются.
    content = raw.get("content")
    raw_event_inner = content.get("rawEvent") if isinstance(content, dict) else None
    if not isinstance(raw_event_inner, dict):
        raw_event_inner = {}
    if key == "move":
        prev_col = prev_col or raw_event_inner.get("from")
        new_col = new_col or raw_event_inner.get("to")

    # события других сущностей проекта: публичный id карточки не присваивается
    if key in ("users", "add-user-to-project", "string"):
        ev.task_public_id = None

    ev.previous_column_id = prev_col
    ev.new_column_id = new_col
    pv = raw.get("previousValue", raw.get("oldValue"))
    nv = raw.get("newValue", raw.get("value"))
    if key == "rename":
        # rename: старое/новое название из content.rawEvent (ТЗ Y3)
        pv = pv or raw_event_inner.get("oldName")
        nv = nv or raw_event_inner.get("newName")
    ev.previous_value = _as_str(pv)
    ev.new_value = _as_str(nv)
    return ev


def event_dedupe_key(ev: BoardEvent) -> str:
    """Стабильный ключ дедупликации события (ТЗ Y3).

    Устойчивый ID в истории отсутствует, поэтому ключ — sha256 (первые 16 hex)
    по кортежу стабильных полей: карточка, тип, время (мс), колонки от/до,
    старое/новое значение и сериализованный content (Y5-fix: два разных
    действия одной миллисекунды различаются содержимым rawEvent).
    """
    ts_ms = str(int(round(ev.timestamp.timestamp() * 1000))) if ev.timestamp else ""
    content = ev.raw_event.get("content") if isinstance(ev.raw_event, dict) else None
    try:
        content_part = (
            json.dumps(content, sort_keys=True, ensure_ascii=False) if content is not None else ""
        )
    except TypeError:  # несериализуемое содержимое — стабильный repr
        content_part = repr(content)
    parts = (
        ev.task_uuid or "",
        str(ev.event_type.value),
        ts_ms,
        ev.previous_column_id or "",
        ev.new_column_id or "",
        ev.previous_value or "",
        ev.new_value or "",
        content_part,
    )
    payload = "\x1f".join(parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def normalize_task(
    raw: dict,
    *,
    source_name: str = "",
    url_builder: Callable[[dict], str] | None = None,
    naive_tz: str | None = None,
) -> Task:
    """Нормализация сырой карточки в Task (ТЗ §8.5, §25.3).

    Реальная форма (ТЗ Y3): выполненность — ``complete``, публичный id —
    ``taskId``; старые формы (``completed``, ``publicId``/``title_tag``)
    остаются поддержанными. Наивные даты источника (createdAt/completeAt)
    интерпретируются в зоне ``naive_tz`` только если она явно задана,
    по умолчанию остаются как в источнике (прежнее поведение).
    stickersInfo сохраняется в raw и не смешивается со stickers.
    """
    t = Task(uuid=raw.get("id") or "", raw=raw)
    t.public_id = raw.get("taskId") or raw.get("publicId") or raw.get("title_tag") or None
    t.title = raw.get("title")
    t.description = raw.get("description")
    t.column_id = raw.get("columnId")
    complete = raw.get("complete")
    if not isinstance(complete, bool):
        complete = raw.get("completed")  # старый формат снимков
    t.completed = complete if isinstance(complete, bool) else None
    t.archived = raw.get("archived") if isinstance(raw.get("archived"), bool) else None
    t.deleted = bool(raw.get("deleted", False))
    au = raw.get("assignedUserIds") or []
    t.assignee_user_ids = tuple(str(x) for x in au)
    st = raw.get("stickers") or {}
    if isinstance(st, dict):
        for k, v in st.items():
            # значение стикера может быть строкой или [{title: ...}]
            if isinstance(v, list):
                parts = []
                for item in v:
                    if isinstance(item, dict):
                        parts.append(str(item.get("title") or item.get("value") or ""))
                    else:
                        parts.append(str(item))
                t.stickers[str(k)] = "+".join(p for p in parts if p)
            elif isinstance(v, dict):
                t.stickers[str(k)] = str(v.get("value") or v.get("title") or "")
            else:
                t.stickers[str(k)] = str(v)
    ca = raw.get("createdAt") or raw.get("timestamp")
    ua = raw.get("updatedAt")
    comp_at = raw.get("completeAt")  # реальная форма (naive, время источника)
    # timestamps через общий парсер; naive_tz применяется только явно
    tz = _resolve_tz(naive_tz) if naive_tz else None

    def _ts(v):
        if not v:
            return None
        if isinstance(v, datetime):
            # прежнее поведение: наивный datetime трактовался как UTC
            return v.replace(tzinfo=tz or UTC) if v.tzinfo is None else v
        try:
            dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None and tz is not None:
            dt = dt.replace(tzinfo=tz)
        return dt

    t.created_at = _ts(ca)
    t.updated_at = _ts(ua)
    t.completed_at = _ts(comp_at)
    if url_builder is not None:
        try:
            t.url = url_builder(raw)
        except Exception:
            t.url = None
    return t
