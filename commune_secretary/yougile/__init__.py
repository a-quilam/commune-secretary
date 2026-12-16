"""Экспериментальное ядро ГорСека 0.2.0: источник данных YouGile.

Слой чтения YouGile: конфигурация идентификаторов, нормализованные модели,
универсальный интерфейс источника (MCP / снимок / тестовый), сбор снимков.
Детерминированный код без LLM; сеть — только в mcp_source.
"""

from commune_secretary.yougile.collector import MeetingCollector
from commune_secretary.yougile.config import Column, SourceDiagnostics, Sticker, YouGileConfig
from commune_secretary.yougile.errors import (
    AuthRequiredError,
    ItemUnavailableError,
    PaginationIncompleteError,
    PermissionDeniedError,
    RateLimitedError,
    SchemaMismatchError,
    SnapshotChecksumMismatchError,
    SnapshotError,
    SnapshotSchemaUnsupportedError,
    SourceError,
    SourceTimeoutError,
    SourceUnavailableError,
)
from commune_secretary.yougile.mcp_source import MCPSource
from commune_secretary.yougile.models import BoardEvent, DataSourceKind, EventType, Task
from commune_secretary.yougile.snapshot_source import SnapshotSource
from commune_secretary.yougile.snapshots import SnapshotStore
from commune_secretary.yougile.source import (
    RetryPolicy,
    classify_http_error,
    normalize_event,
    normalize_task,
    paginate,
)

__all__ = [
    "paginate",
    "normalize_task",
    "normalize_event",
    "classify_http_error",
    "RetryPolicy",
    "SourceDiagnostics",
    "AuthRequiredError",
    "BoardEvent",
    "Column",
    "DataSourceKind",
    "EventType",
    "ItemUnavailableError",
    "MCPSource",
    "MeetingCollector",
    "PaginationIncompleteError",
    "PermissionDeniedError",
    "RateLimitedError",
    "SchemaMismatchError",
    "SnapshotChecksumMismatchError",
    "SnapshotError",
    "SnapshotSchemaUnsupportedError",
    "SnapshotSource",
    "SnapshotStore",
    "SourceError",
    "SourceTimeoutError",
    "SourceUnavailableError",
    "Sticker",
    "Task",
    "YouGileConfig",
]
