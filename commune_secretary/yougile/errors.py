"""Иерархия ошибок источника YouGile (ТЗ §10.2, §30).

Технические ошибки источника отделены от ошибок снимков. Каждая ошибка несёт
стабильный diagnostic_code для машинной диагностики (ТЗ §30) и не содержит
секретов.
"""

from __future__ import annotations


class SourceError(Exception):
    """Базовая ошибка источника YouGile."""

    diagnostic_code = "SOURCE_ERROR"

    def __init__(self, message: str = "", *, detail: str | None = None):
        super().__init__(message)
        self.detail = detail

    def __str__(self) -> str:
        base = super().__str__() or self.diagnostic_code
        return f"{base} [code={self.diagnostic_code}]" + (
            f" detail={self.detail}" if self.detail else ""
        )


class AuthRequiredError(SourceError):
    """Отсутствует/просрочен токен или авторизация (HTTP 401)."""

    diagnostic_code = "SOURCE_AUTH_REQUIRED"


class PermissionDeniedError(SourceError):
    """Токен есть, прав на операцию/объект нет (HTTP 403)."""

    diagnostic_code = "SOURCE_PERMISSION_DENIED"


class SourceUnavailableError(SourceError):
    """Источник недоступен (сеть, DNS, 5xx)."""

    diagnostic_code = "SOURCE_UNAVAILABLE"


class SourceTimeoutError(SourceError):
    """Таймаут запроса к источнику."""

    diagnostic_code = "SOURCE_TIMEOUT"


class RateLimitedError(SourceError):
    """Ограничение частоты запросов (HTTP 429 / Retry-After)."""

    diagnostic_code = "SOURCE_RATE_LIMITED"

    def __init__(self, message: str = "", *, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class SchemaMismatchError(SourceError):
    """Ответ источника не соответствует ожидаемой схеме/версии."""

    diagnostic_code = "SOURCE_SCHEMA_MISMATCH"


class TotalDeclarationMismatchError(SchemaMismatchError):
    """Текст и structuredContent по-разному объявили total/totalItems.

    Для прямого call_tool это ошибка схемы; пагинация превращает её в
    неполный результат, а не доверяет ни одному из объявлений.
    """


class ItemUnavailableError(SourceError):
    """Отдельный объект (карточка/страница/история) недоступен.

    Ошибка одного объекта не должна ронять обработку остальных (ТЗ §10.2).
    """

    diagnostic_code = "SOURCE_ITEM_UNAVAILABLE"

    def __init__(self, message: str = "", *, item_id: str | None = None):
        super().__init__(message)
        self.item_id = item_id


class PaginationIncompleteError(SourceError):
    """Пагинация не завершена (превышен лимит страниц, повреждённый cursor)."""

    diagnostic_code = "SOURCE_PAGINATION_INCOMPLETE"

    def __init__(self, message: str = "", *, pages_read: int = 0, last_cursor: str | None = None):
        super().__init__(message)
        self.pages_read = pages_read
        self.last_cursor = last_cursor


# ==== Снимки ====


class SnapshotError(Exception):
    """Базовая ошибка снимков."""

    diagnostic_code = "SNAPSHOT_ERROR"


class SnapshotChecksumMismatchError(SnapshotError):
    """Контрольная сумма содержимого снимка не совпала."""

    diagnostic_code = "SNAPSHOT_CHECKSUM_MISMATCH"


class SnapshotSchemaUnsupportedError(SnapshotError):
    """Версия схемы снимка не поддерживается этой версией кода."""

    diagnostic_code = "SNAPSHOT_SCHEMA_UNSUPPORTED"

    def __init__(self, message: str = "", *, schema_version: str | None = None):
        super().__init__(message)
        self.schema_version = schema_version
