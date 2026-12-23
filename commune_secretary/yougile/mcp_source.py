"""MCPSource — источник реальных данных YouGile через MCP (ТЗ §9, §10).

Подтверждённый транспортный контракт (исследование 16.12.2026, см.
MCP_FEASIBILITY_REPORT.md):

- эндпоинт: https://yougile.com/data/ai/mcp (Streamable HTTP);
- авторизация: Authorization: Bearer <token>; без токена HTTP 401,
  JSON-RPC ошибка -32001 «Missing authorization token»;
- OAuth: issuer https://yougile.com, authorization_endpoint
  /data/oauth/authorize, token_endpoint /data/oauth/token, PKCE S256,
  scopes read / read-write; Bearer-альтернатива для клиентов без OAuth:
  токен из «My profile → AI assistants (MCP)» в YOUGILE_MCP_TOKEN;
- вычислительный handshake MCP (initialize → tools/list → tools/call)
  выполняется без LLM и без браузера.

Токен берётся из окружения/переданного провайдера и никогда не логируется и
не попадает в снимки. Реальные вызовы выполняются только при наличии токена
владельцем; класс пригоден для read-only проверок (ТЗ §6.2).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import uuid as uuid_mod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..clock import Clock, SystemClock
from .config import SourceDiagnostics, YouGileConfig
from .errors import (
    AuthRequiredError,
    ItemUnavailableError,
    PaginationIncompleteError,
    PermissionDeniedError,
    RateLimitedError,
    SchemaMismatchError,
    SourceError,
    SourceTimeoutError,
    SourceUnavailableError,
    TotalDeclarationMismatchError,
)
from .links import make_url_builder
from .models import (
    BoardEvent,
    CardCoverage,
    CardData,
    MeetingPage,
    StickerDefinition,
    Task,
)
from .source import (
    BaseSource,
    Result,
    RetryPolicy,
    _resolve_tz,
    classify_http_error,
    event_dedupe_key,
    normalize_event,
    normalize_task,
)
from .timeparse import parse_meeting_datetime

MCP_ENDPOINT_DEFAULT = "https://yougile.com/data/ai/mcp"
PROTOCOL_VERSION = "2025-06-18"

# Фактический контракт MCP (ТЗ Y2, probe15/probe18 16.12.2026): аргументы
# get_event_history — {start, end, filters, cursor}; boardId недопустим
# («unknown arguments boardId»). start/end — ISO-строки с зоной; start по
# умолчанию — подтверждённая живым вызовом константа.
EVENT_START_DEFAULT = "2019-01-01T00:00:00+03:00"

# CLI-путь (from_env без явного retry) получает ограниченные повторы
# преходящих ошибок по умолчанию (§24, ревизия 16.12: M1) — не no-op.
_CLI_DEFAULT_RETRY = RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=8.0)

# HTTP-транспорт (инжектируется; по умолчанию urllib stdlib — без новых зависимостей)


class _DuplicateJSONKeyError(SchemaMismatchError):
    """Повтор ключа в исходном JSON делает результат страницы неоднозначным."""


def _no_duplicate_json_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateJSONKeyError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _wire_value_equal(a: Any, b: Any) -> bool:
    """Строгое равенство значений JSON-ответа: bool/float не равны int.

    Python считает ``False == 0 == 0.0``; для объявлений total это опасно:
    текстовое ``total=0`` маскировало structuredContent ``total=false`` и
    план считался полным. Тип должен совпадать.
    """
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_wire_value_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_wire_value_equal(x, y) for x, y in zip(a, b, strict=True))
    return bool(a == b)


def _strict_total_declaration(obj: Any, *, label: str, logical: str) -> int | None:
    """Вернуть согласованное целое объявление total/totalItems или ошибку схемы.

    bool/float/строка и расхождение алиасов внутри одного объекта запрещены:
    иначе ``{"totalItems":0,"total":2}`` можно было бы принять за пустой
    полный ответ. None означает отсутствие объявления.
    """
    if not isinstance(obj, dict):
        return None
    vals: list[int] = []
    for key in ("totalItems", "total"):
        if key not in obj or obj.get(key) is None:
            continue
        value = obj.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise TotalDeclarationMismatchError(
                f"{logical}: invalid {label}.{key} value {value!r}"[:500]
            )
        vals.append(value)
    if len(set(vals)) > 1:
        raise TotalDeclarationMismatchError(
            f"{logical}: {label} declares conflicting total/totalItems {vals}"
        )
    return vals[0] if vals else None


def _decode_tool_text(texts: list[str], joined: str, logical: str, sc_decl: int | None) -> Any:
    """MCP может разбить один JSON на части или вернуть несколько документов."""
    try:
        return json.loads(joined, object_pairs_hook=_no_duplicate_json_keys)
    except json.JSONDecodeError:
        if len(texts) < 2:
            raise
        # Не теряем JSON среди пояснений при откате к structuredContent.
        documents = []
        for text in texts:
            try:
                document = json.loads(text, object_pairs_hook=_no_duplicate_json_keys)
            except json.JSONDecodeError:
                continue
            if isinstance(document, dict):
                documents.append(document)
        if not documents:
            raise
        totals = {
            _strict_total_declaration(doc, label="text", logical=logical) for doc in documents
        }
        totals.add(sc_decl)
        totals.discard(None)
        if len(totals) > 1:
            raise TotalDeclarationMismatchError(
                f"{logical}: conflicting totals in MCP text blocks"
            ) from None
        if any(not _wire_value_equal(documents[0], doc) for doc in documents[1:]):
            raise SchemaMismatchError(f"{logical}: conflicting MCP text blocks") from None
        return documents[0]


@dataclass
class MCPSessionState:
    """Состояние MCP-сессии (session id выдаёт сервер в заголовке)."""

    session_id: str | None = None
    initialized: bool = False
    tools: dict[str, dict] = field(default_factory=dict)  # name -> tool schema


def _post_json(
    url: str, payload: dict, headers: dict, timeout: float
) -> tuple[int, dict, dict, str]:
    """POST JSON, вернуть (status, parsed_body, response_headers, text).

    Поддерживает ответы application/json и text/event-stream (MCP Streamable
    HTTP: JSON-RPC-ответ может быть обёрнут в SSE-кадр `data: {...}`).
    """
    import urllib.error
    import urllib.request

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - URL фикс. конфигурацией
            status = resp.status
            rheaders = {k.lower(): v for k, v in resp.headers.items()}
            text = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        status = e.code
        rheaders = {k.lower(): v for k, v in e.headers.items()}
        text = e.read().decode("utf-8", errors="replace")
    except (TimeoutError, urllib.error.URLError) as e:
        # §24: сетевой тайм-аут и недоступность сети — преходящая ошибка источника
        raise SourceTimeoutError(f"source timed out or unreachable: {type(e).__name__}") from e
    ct = rheaders.get("content-type", "")
    body: dict = {}
    if "text/event-stream" in ct:
        m = re.search(r"^data:\s*(\{.*\})\s*$", text, re.MULTILINE)
        if m:
            body = json.loads(m.group(1), object_pairs_hook=_no_duplicate_json_keys)
    elif text.strip():
        try:
            body = json.loads(text, object_pairs_hook=_no_duplicate_json_keys)
        except json.JSONDecodeError:
            body = {}
    return status, body, rheaders, text


def _clip(text: str, limit: int = 500) -> str:
    """Обрезать текст ошибки источника до 500 символов (ТЗ Y1)."""
    return text if len(text) <= limit else text[:limit]


def _sc_has_error(obj: Any) -> bool:
    """Ошибочный объект внутри structuredContent (Y1): ключ error или success=false."""
    return isinstance(obj, dict) and ("error" in obj or obj.get("success") is False)


class _UrllibTransport:
    """Минимальный HTTP-транспорт на stdlib (нет новых зависимостей, ТЗ §34)."""

    def post(
        self, url: str, payload: dict, headers: dict, timeout: float
    ) -> tuple[int, dict, dict, str]:
        return _post_json(url, payload, headers, timeout)


def _event_dedupe_key(raw: dict) -> str:
    """Стабильный ключ дедупликации сырого события (Y3b, дефект 2).

    Реальные события YouGile не содержат event_id — ключ считается по
    нормализованному событию (sha256 стабильных полей, source.event_dedupe_key).
    """
    return event_dedupe_key(normalize_event(raw, source_name="mcp"))


class MCPSource(BaseSource):
    """Источник реальных данных через MCP Streamable HTTP.

    Использование (вне изолированного ns, при наличии токена):

        src = MCPSource.from_env()   # YOUGILE_MCP_TOKEN
        src.initialize()
        result = src.list_open_tasks()

    Все операции read-only. Токен не логируется и не попадает в Result.
    """

    # Документированные имена инструментов могут иметь префикс сервера —
    # обнаруживаются по фактической схеме (ТЗ §9.2).
    TOOL_CANDIDATES = {
        "get_project_tree": ("get_project_tree", "project_tree", "yougile_get_project_tree"),
        "kb_list_pages": ("kb_list_pages", "list_kb_pages", "yougile_kb_list_pages"),
        "kb_get_page": ("kb_get_page", "get_kb_page", "yougile_kb_get_page"),
        "get_event_history": ("get_event_history", "list_events", "yougile_get_event_history"),
        "get_task_history": ("get_task_history", "task_history", "yougile_get_task_history"),
        "get_task_data": ("get_task_data", "get_task", "yougile_get_task_data"),
        "search_tasks": ("search_tasks", "list_tasks", "yougile_search_tasks"),
        "list_stickers": ("list_stickers", "string_stickers", "yougile_list_stickers"),
    }

    def __init__(
        self,
        token_provider: Callable[[], str | None],
        *,
        endpoint: str = MCP_ENDPOINT_DEFAULT,
        config: YouGileConfig | None = None,
        timeout: float = 30.0,
        transport: Any = None,
        retry: RetryPolicy | None = None,
        clock: Clock | None = None,
    ):
        # §24 (M1): без явного retry — ограниченный повтор преходящих ошибок,
        # а не no-op: production-путь CLI использует from_env без retry.
        super().__init__(retry if retry is not None else _CLI_DEFAULT_RETRY)
        self._token_provider = token_provider
        self.clock = clock or SystemClock()
        self.endpoint = endpoint
        self.config = config or YouGileConfig()
        self.timeout = timeout
        self.transport = transport or _UrllibTransport()
        self.state = MCPSessionState()
        self.diagnostics = SourceDiagnostics()
        # Q1 §B: naive createdAt/completeAt MCP-карточек — зона представления
        # API неизвестна по умолчанию; без подтверждённой source_naive_timezone
        # штампы читаются как None (не угадываем). Установленная зона
        # валидируется; невалидная — diagnostic и None, без падения.
        self._naive_tz = self._resolve_naive_tz()
        # Q3 §A: единый построитель ссылок карточек (протокол и опросы);
        # без подтверждённой team_base возвращает None — фиктивных ссылок нет
        self._url_builder = make_url_builder(self.config.team_base)
        self._reinitializing = False  # защита от рекурсии re-initialize (M2)

    def _resolve_naive_tz(self) -> str | None:
        """Подтверждённая зона naive-штампов (Q1 §B); иначе None + diagnostic.

        normalize_task принимает строку и применяет её только к naive-штампам,
        поэтому здесь строка только валидируется: зона по умолчанию неизвестна
        (None = штампы остаются неизвестными), фолбэка на UTC/MSK нет.
        """
        spec = self.config.source_naive_timezone
        if not spec:
            self.diagnostics.add(
                "SOURCE_NAIVE_TIME_UNVERIFIED",
                "source_naive_timezone is not set; naive API stamps"
                " (createdAt/completeAt/updatedAt) are read as None",
                severity="info",
                impact="naive task timestamps are unknown instead of assumed",
                remediation="verify the API presentation zone with control pairs"
                " and set source_naive_timezone with provenance",
            )
            return None
        if _resolve_tz(spec) is None:
            self.diagnostics.add(
                "yougile_naive_tz_invalid",
                f"source_naive_timezone {spec!r} is not a valid IANA zone or offset;"
                " naive stamps stay None",
                impact="naive task timestamps are unknown",
                remediation="set source_naive_timezone to a valid IANA zone or fixed offset",
            )
            return None
        return spec

    @classmethod
    def from_env(cls, env: dict | None = None, **kwargs: Any) -> MCPSource:
        e = env if env is not None else os.environ
        return cls(lambda: e.get("YOUGILE_MCP_TOKEN"), **kwargs)

    # ==== MCP handshake ====

    def _headers(self) -> dict:
        token = self._token_provider()
        if not token:
            raise AuthRequiredError(
                "YOUGILE MCP token is not available (set YOUGILE_MCP_TOKEN or authorize via OAuth)"
            )
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        if self.state.session_id:
            h["Mcp-Session-Id"] = self.state.session_id
        return h

    def _rpc(self, method: str, params: dict | None = None) -> dict:
        """JSON-RPC вызов; переносит JSON-RPC/HTTP ошибки в иерархию SourceError.

        Истечение сессии (§24, M2): HTTP 404 после initialize или JSON-RPC
        «Session not found» — сессия сбрасывается и выполняется ровно один
        re-initialize, затем запрос повторяется; повторный отказ — исключение.
        """
        payload = {
            "jsonrpc": "2.0",
            "id": str(uuid_mod.uuid4()),
            "method": method,
            "params": params or {},
        }
        try:
            status, body, headers, _text = self.transport.post(
                self.endpoint, payload, self._headers(), self.timeout
            )
        except TimeoutError as e:
            # §24: сетевой тайм-аут у любого транспорта — преходящая ошибка источника
            # (URLError конвертируется внутри _post_json)
            raise SourceTimeoutError(f"source timed out: {type(e).__name__}") from e
        sid = headers.get("mcp-session-id")
        if sid:
            self.state.session_id = sid
        err = body.get("error") if isinstance(body, dict) else None
        session_expired = (
            not self._reinitializing
            and method != "initialize"
            and self.state.initialized
            and (
                status == 404
                or (
                    err is not None
                    and (str(err.get("message") or "").lower().startswith("session not found"))
                )
            )
        )
        if session_expired:
            return self._reinitialize_and_retry(payload)
        if status in (401, 403, 429) or status >= 500:
            raise classify_http_error(status, None, headers.get("retry-after"))
        if status >= 400:
            raise SourceError(f"MCP endpoint returned HTTP {status}")
        if err:
            code = err.get("code")
            msg = str(err.get("message") or "mcp error")
            if code == -32001 or "auth" in msg.lower() and "token" in msg.lower():
                raise AuthRequiredError(msg)
            if code == -32000 and "not allowed" in msg.lower():
                raise PermissionDeniedError(msg)
            raise SourceError(f"MCP error {code}: {msg}")
        result = body.get("result") if isinstance(body, dict) else None
        if result is None:
            raise SchemaMismatchError("MCP response has no result field")
        return result

    def _reinitialize_and_retry(self, payload: dict) -> dict:
        """Истёкшая сессия: полный re-initialize и один повтор исходного вызова.

        Повтор выполняется без захода в ветку session_expired (initialize
        сбрасывает флаги), поэтому вторая неудача поднимается как обычная
        ошибка, а не бесконечный цикл (§24, M2).
        """
        self.state.session_id = None
        self.state.initialized = False
        self.state.tools.clear()
        self._reinitializing = True
        try:
            self.initialize()
        finally:
            self._reinitializing = False
        retry_payload = dict(payload)
        retry_payload["id"] = str(uuid_mod.uuid4())
        status, body, headers, _text = self.transport.post(
            self.endpoint, retry_payload, self._headers(), self.timeout
        )
        sid = headers.get("mcp-session-id")
        if sid:
            self.state.session_id = sid
        if status in (401, 403, 429) or status >= 500:
            raise classify_http_error(status, None, headers.get("retry-after"))
        if status >= 400:
            raise SourceError(f"MCP endpoint returned HTTP {status} after re-initialize")
        err = body.get("error") if isinstance(body, dict) else None
        if err:
            code = err.get("code")
            msg = str(err.get("message") or "mcp error")
            raise SourceError(f"MCP error {code}: {msg} (after re-initialize)")
        result = body.get("result") if isinstance(body, dict) else None
        if result is None:
            raise SchemaMismatchError("MCP response has no result field after re-initialize")
        return result

    def initialize(self) -> dict:
        """MCP initialize + уведомление; собирает фактический список инструментов.

        Ошибка tools/list (§24, M4) не глотается: недоступный список
        инструментов — не «успешная инициализация», иначе CLI печатает
        AUTH_OK при неработающем источнике. Повторная неудача initialize()
        идёт без re-initialize (ветка session_expired отключена).
        """
        saved_reinit = self._reinitializing
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "horsec-experimental-core", "version": "0.2.0-alpha1"},
            },
        )
        with contextlib.suppress(SourceError):
            self._rpc("notifications/initialized")  # уведомление может не требовать ответа
        self.state.initialized = True
        try:
            tools = self._rpc("tools/list", {})
            for t in tools.get("tools", []):
                self.state.tools[str(t.get("name"))] = t
        except SourceError as e:
            # M4: сброс partial-состояния — инициализация не завершена
            self.state.initialized = False
            self.state.session_id = None
            raise SourceUnavailableError(
                f"MCP initialize incomplete: tools/list failed: {e}"
            ) from e
        finally:
            self._reinitializing = saved_reinit
        return result

    def _tool_name(self, logical: str) -> str:
        """Найти фактическое имя инструмента (возможен префикс, ТЗ §9.2)."""
        if not self.state.tools:
            return logical
        candidates = self.TOOL_CANDIDATES.get(logical, (logical,))
        for cand in candidates:
            if cand in self.state.tools:
                return cand
        for name in self.state.tools:
            if name.endswith(logical):
                return name
        raise SourceError(f"MCP tool for {logical!r} not found in tools/list")

    def call_tool(self, logical: str, arguments: dict) -> dict:
        """Вызов инструмента с ретраями; возвращает распакованный контент.

        Y1 (ТЗ 17.12.2026): ошибочные формы ответа не маскируются под пустой
        результат — MCP isError, ошибочный объект внутри structuredContent и
        ответ без content/structuredContent поднимают SourceError
        (SchemaMismatchError для искажённых форм). «Invalid arguments» —
        не retry-класс (SchemaMismatchError не повторяется _with_retry).
        """
        name = self._tool_name(logical)
        result = self._with_retry(
            lambda: self._rpc("tools/call", {"name": name, "arguments": arguments})
        )
        content = result.get("content") or []
        texts = []
        for c in content:
            if isinstance(c, dict) and c.get("type") == "text":
                texts.append(str(c.get("text") or ""))
        joined = "\n".join(texts).strip()
        sc = result.get("structuredContent") or {}
        if result.get("isError"):
            low = joined.lower()
            if "auth" in low or "token" in low:
                raise AuthRequiredError(_clip(joined))
            if "rate limit" in low or "too many requests" in low:
                raise RateLimitedError(_clip(joined))
            raise SourceError(_clip(joined) or f"{logical}: MCP tool reported isError")
        if sc and _sc_has_error(sc):
            raise SchemaMismatchError(f"{logical}: error in structuredContent: {sc!r}"[:500])
        sc_decl = (
            _strict_total_declaration(sc, label="structuredContent", logical=logical)
            if isinstance(sc, dict) else None
        )
        if not joined:
            if not sc:
                raise SchemaMismatchError(
                    f"{logical}: MCP tool returned neither content nor structuredContent"
                )
            if _sc_has_error(sc):
                raise SchemaMismatchError(f"{logical}: error in structuredContent: {sc!r}"[:500])
            if isinstance(sc, dict):
                # structuredContent-only: поднимаем поля на верхний уровень,
                # чтобы курсор/список читались одинаково с текстовым JSON-ответом
                out = dict(sc)
                out["structuredContent"] = sc
                out["_raw"] = result
                return out
            return {"_raw": result, "structuredContent": sc}
        try:
            parsed = _decode_tool_text(texts, joined, logical, sc_decl)
        except json.JSONDecodeError:
            if not sc:
                raise SchemaMismatchError(
                    f"{logical}: MCP tool returned non-JSON text instead of result: {_clip(joined)}"
                ) from None
            if _sc_has_error(sc):
                raise SchemaMismatchError(
                    f"{logical}: error in structuredContent: {sc!r}"[:500]
                ) from None
            out = dict(sc) if isinstance(sc, dict) else {}
            out["text"] = joined
            out["structuredContent"] = sc
            return out
        except ValueError as exc:
            raise SchemaMismatchError(
                f"{logical}: invalid JSON text ({exc}): {_clip(joined)}"
            ) from None
        if isinstance(parsed, dict):
            if _sc_has_error(parsed) or _sc_has_error(sc):
                raise SchemaMismatchError(f"{logical}: error in tool response: {_clip(joined)}")
            parsed_decl = _strict_total_declaration(
                parsed, label="text", logical=logical
            )
            if (parsed_decl is not None and sc_decl is not None
                    and parsed_decl != sc_decl):
                raise TotalDeclarationMismatchError(
                    f"{logical}: text total={parsed_decl} disagrees with "
                    f"structuredContent total={sc_decl}"
                )
            if isinstance(sc, dict):
                structural = {
                    "items",
                    "pages",
                    "events",
                    "availableStickers",
                    "taskFullInfo",
                    "page",
                    "tree",
                    "nextCursor",
                    "cursor",
                    "totalItems",
                    "total",
                }
                for k, v in sc.items():
                    if k in structural and k in parsed and not _wire_value_equal(parsed[k], v):
                        err_cls = (
                            TotalDeclarationMismatchError
                            if k in ("totalItems", "total")
                            else SchemaMismatchError
                        )
                        raise err_cls(f"{logical}: text and structuredContent disagree on {k!r}")
                    parsed.setdefault(k, v)
                parsed["structuredContent"] = sc
            else:
                parsed.setdefault("structuredContent", sc)
            return parsed
        if isinstance(sc, dict):
            out = dict(sc)
            out["structuredContent"] = sc
            out["value"] = parsed
            return out
        return {"value": parsed, "structuredContent": sc}

    # ==== Реализация контракта YouGileSource ====

    def _paginate_tool(
        self,
        logical: str,
        args: dict,
        list_keys: tuple[str, ...],
        *,
        id_field: str = "id",
        dedupe_key: Callable[[dict], str] | None = None,
        missing_list_code: str | None = None,
    ) -> Result:
        """Обход курсорной пагинации инструмента (ТЗ §10.1).

        Следующая страница запрашивается по nextCursor/cursor из ответа.
        Дубликаты на границах страниц отбрасываются по id_field; если задан
        dedupe_key (Y3b, дефект 2: реальные события не содержат event_id) —
        ключ элемента вычисляется им (сырой dict -> normalize_event ->
        event_dedupe_key). При повторяющемся/повреждённом курсоре или
        превышении лимита страниц результат помечается complete=False
        (частичные данные не выдаются за полные), ошибки —
        PaginationIncompleteError через Result.errors.
        """
        from .errors import PaginationIncompleteError

        items: list = []
        raw_pages: list[dict] = []
        seen_ids: set[str] = set()
        seen_raw: dict[str, Any] = {}
        conflict_ids: set[str] = set()
        seen_cursors: set[str] = set()
        seen_page_sigs: set[str] = set()
        cursor: str | None = None
        complete = True
        page_errors: list = []
        total: int | None = None  # Q5 §B: заявленный источником totalItems
        saw_total_decl = False

        # Мандат 0.2.5: без молчаливого лимита MAX_PAGES — идём до null
        # nextCursor; защита от зацикливания — повтор cursor/страницы.
        while True:
            call_args = dict(args)
            if cursor is not None:
                call_args["cursor"] = cursor
            try:
                data = self.call_tool(logical, call_args)
            except (TotalDeclarationMismatchError, _DuplicateJSONKeyError) as exc:
                # Только распознанные декодером нарушения. Текст сообщения
                # об ошибке источника не определяет её тип.
                complete = False
                page_errors.append(
                    PaginationIncompleteError(
                        f"{logical}: schema error: {exc}"[:200],
                        pages_read=len(raw_pages),
                        last_cursor=str(cursor) if cursor is not None else None,
                    )
                )
                break
            except PaginationIncompleteError:
                complete = False
                break
            raw_pages.append(data)
            if any(key in data and data.get(key) is not None for key in ("totalItems", "total", "totalMessages")):
                saw_total_decl = True
            decls: list[int] = []
            invalid_decl = False
            for key in ("totalItems", "total"):
                if key not in data or data.get(key) is None:
                    continue
                value = data.get(key)
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    invalid_decl = True
                    complete = False
                    page_errors.append(
                        PaginationIncompleteError(
                            f"{logical}: invalid {key} value {value!r}"[:200],
                            pages_read=len(raw_pages),
                            last_cursor=None,
                        )
                    )
                else:
                    decls.append(value)
            if not invalid_decl and decls:
                declared = decls[0]
                if any(d != declared for d in decls[1:]):
                    complete = False
                    page_errors.append(
                        PaginationIncompleteError(
                            f"{logical}: conflicting total declarations {decls}",
                            pages_read=len(raw_pages),
                            last_cursor=None,
                        )
                    )
                elif total is not None and total != declared:
                    complete = False
                    page_errors.append(
                        PaginationIncompleteError(
                            f"{logical}: conflicting totalItems {total} vs {declared}",
                            pages_read=len(raw_pages),
                            last_cursor=None,
                        )
                    )
                    total = declared
                else:
                    total = declared
            nxt = data.get("nextCursor") or data.get("cursor") or None
            page = None
            for key in list_keys:
                if isinstance(data.get(key), list):
                    page = data[key]
                    break
            if page is None:
                if nxt in ("", None):
                    if missing_list_code is not None and not saw_total_decl:
                        # Ответ без ключа списка и без заявленного total —
                        # не легальный пустой успех, а неполная выборка.
                        page_errors.append(
                            PaginationIncompleteError(
                                f"{logical}: {missing_list_code}: missing list key ({', '.join(list_keys)})",
                                pages_read=len(raw_pages),
                                last_cursor=None,
                            )
                        )
                        return Result(
                            items=items,
                            complete=False,
                            errors=page_errors,
                            raw_pages=raw_pages,
                            total=total,
                            pages=len(raw_pages),
                        )
                    if total is not None and total > 0:
                        # заявлено >0 элементов, но ключа списка нет — не пустой успех
                        page_errors.append(
                            PaginationIncompleteError(
                                f"{logical}: missing list key ({', '.join(list_keys)})"
                                f" with total={total}",
                                pages_read=len(raw_pages),
                                last_cursor=None,
                            )
                        )
                        return Result(
                            items=items,
                            complete=False,
                            errors=page_errors,
                            raw_pages=raw_pages,
                            total=total,
                            pages=len(raw_pages),
                        )
                    # последняя пустая страница без ключа списка — пустой результат
                    if total is not None and total != len(items):
                        page_errors.append(
                            PaginationIncompleteError(
                                f"{logical}: declared total={total} but got {len(items)} items",
                                pages_read=len(raw_pages),
                                last_cursor=None,
                            )
                        )
                        return Result(
                            items=items,
                            complete=False,
                            errors=page_errors,
                            raw_pages=raw_pages,
                            total=total,
                            pages=len(raw_pages),
                        )
                    return Result(
                        items=items,
                        complete=complete,
                        errors=page_errors,
                        raw_pages=raw_pages,
                        total=total,
                        pages=len(raw_pages),
                    )
                # Y1: страница без ожидаемого ключа списка и с курсором —
                # не «пусто», а незавершённая пагинация
                page_errors.append(
                    PaginationIncompleteError(
                        f"{logical}: page {len(raw_pages)} lacks list key ({', '.join(list_keys)})",
                        pages_read=len(raw_pages),
                        last_cursor=str(nxt),
                    )
                )
                return Result(items=items, complete=False, errors=page_errors, raw_pages=raw_pages)
            # Мандат 0.2.5: сервер не должен бесконечно отдавать одну и ту же
            # страницу под разными cursor — это неоднозначность границы.
            try:
                page_sig = hashlib.sha256(
                    json.dumps(page, sort_keys=True, ensure_ascii=False).encode()
                ).hexdigest()
            except TypeError:
                page_sig = repr(page)
            if page_sig in seen_page_sigs:
                complete = False
                break
            seen_page_sigs.add(page_sig)
            for raw in page:
                if dedupe_key is not None and isinstance(raw, dict):
                    eid = dedupe_key(raw)
                else:
                    eid = str(raw.get(id_field) or "") if isinstance(raw, dict) else ""
                if eid and eid in conflict_ids:
                    continue
                if eid and eid in seen_ids:
                    if seen_raw.get(eid) == raw:
                        continue  # идентичный дубль на границе страниц
                    # конфликтующий дубль (например, изменился исполнитель):
                    # не выбираем молча одно из значений — исключаем id и
                    # помечаем результат неполным
                    conflict_ids.add(eid)
                    items = [
                        x
                        for x in items
                        if not (
                            isinstance(x, dict)
                            and (
                                dedupe_key(x)
                                if dedupe_key is not None
                                else str(x.get(id_field) or "")
                            )
                            == eid
                        )
                    ]
                    page_errors.append(
                        PaginationIncompleteError(
                            f"{logical}: conflicting duplicate id {eid}",
                            pages_read=len(raw_pages),
                            last_cursor=str(nxt),
                        )
                    )
                    complete = False
                    continue
                if eid:
                    seen_ids.add(eid)
                    seen_raw[eid] = raw
                items.append(raw)
            if nxt in ("", None):
                if total is not None and total != len(items):
                    complete = False
                    page_errors.append(
                        PaginationIncompleteError(
                            f"{logical}: declared total={total} but got {len(items)} items",
                            pages_read=len(raw_pages),
                            last_cursor=None,
                        )
                    )
                return Result(
                    items=items,
                    complete=complete,
                    errors=page_errors,
                    raw_pages=raw_pages,
                    total=total,
                    pages=len(raw_pages),
                )
            if nxt in seen_cursors:
                complete = False  # повторяющийся курсор — полнота не гарантируется
                break
            seen_cursors.add(str(nxt))
            cursor = str(nxt)
        if not complete:
            page_errors.append(
                PaginationIncompleteError(
                    f"{logical}: pagination did not complete",
                    pages_read=len(raw_pages),
                    last_cursor=cursor,
                )
            )
        return Result(
            items=items,
            complete=False,
            errors=page_errors,
            raw_pages=raw_pages,
            total=total,
            pages=len(raw_pages),
        )

    def get_project_structure(self) -> dict:
        return self.call_tool(
            "get_project_tree", {"id": None, "cursor": None, "projectState": "active"}
        )

    def list_meeting_pages(self) -> Result:
        res = self._paginate_tool(
            "kb_list_pages", {"boardId": self.config.header_board_uuid}, ("pages",)
        )
        pages = []
        for raw in res.items:
            created, _c1 = parse_meeting_datetime(raw.get("createdAt"))
            updated, _c2 = parse_meeting_datetime(raw.get("updatedAt"))
            pages.append(
                MeetingPage(
                    page_uuid=str(raw.get("id") or ""),
                    title=raw.get("title"),
                    created_at=created,
                    updated_at=updated,
                    raw=raw,
                )
            )
        res.items = pages
        return res

    # Транзитные ошибки (M3, ревизия 16.12): retry-классы не «развенчивают»
    # существование объекта — их нужно пропускать дальше без подмены классом
    # ItemUnavailableError, чтобы ретраи/бэкофф и диагностика работали.
    _TRANSIT_ERRORS = (SourceTimeoutError, SourceUnavailableError, RateLimitedError)

    def get_meeting_page(self, page_uuid: str) -> MeetingPage:
        raw_pages: list[dict] = []
        base_raw: dict | None = None
        chunks: list[str] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        seen_chunk_sigs: set[str] = set()
        complete = True
        while True:
            try:
                # Y2 (probe15): kb_get_page принимает {id, cursor}, не pageId/boardId.
                data = self.call_tool("kb_get_page", {"id": page_uuid, "cursor": cursor})
            except self._TRANSIT_ERRORS:
                raise  # тайм-аут/недоступность/лимит — не «страница отсутствует» (M3)
            except PaginationIncompleteError:
                raise
            except SourceError as e:
                raise ItemUnavailableError(
                    f"meeting page {page_uuid} unavailable", item_id=page_uuid
                ) from e
            raw_pages.append(data)
            page_obj = data.get("page") if isinstance(data, dict) else None
            if not isinstance(page_obj, dict):
                if base_raw is None:
                    raise SchemaMismatchError("kb_get_page: response has no 'page' object")
                page_obj = {}
            if base_raw is None:
                base_raw = dict(page_obj)
            # Чанки: content может лежать в page.content или (в обёртке) сверху.
            content = (
                page_obj.get("content") if "content" in page_obj else data.get("content")
            )
            if isinstance(content, str):
                chunks.append(content)
            nxt = data.get("nextCursor") if "nextCursor" in data else page_obj.get("nextCursor")
            if nxt is None or nxt == "":
                break
            if str(nxt) in seen_cursors or str(nxt) == str(cursor):
                complete = False
                break
            # Повтор того же чанка под новым cursor — зацикливание/дубль.
            chunk_sig = repr((content if isinstance(content, str) else None,))
            if chunk_sig in seen_chunk_sigs:
                complete = False
                break
            seen_chunk_sigs.add(chunk_sig)
            seen_cursors.add(str(nxt))
            cursor = str(nxt)
        if not complete:
            raise PaginationIncompleteError(
                f"kb_get_page {page_uuid}: pagination did not complete",
                pages_read=len(raw_pages),
                last_cursor=cursor,
            )
        assert base_raw is not None
        created, _c1 = parse_meeting_datetime(base_raw.get("createdAt"))
        updated, _c2 = parse_meeting_datetime(base_raw.get("updatedAt"))
        if chunks:
            content_markdown: str | None = "".join(chunks)
        elif isinstance(base_raw.get("content"), str):
            content_markdown = base_raw.get("content")
        else:
            content_markdown = _md_from_blocks(base_raw)
        return MeetingPage(
            page_uuid=str(base_raw.get("id") or page_uuid),
            title=base_raw.get("title"),
            content_markdown=content_markdown,
            created_at=created,
            updated_at=updated,
            raw=base_raw,
        )

    def get_board_events(
        self, board_uuid: str, since: datetime | None = None, until: datetime | None = None
    ) -> Result:
        # Y2 (probe15): get_event_history — только {start, end, filters, cursor};
        # boardId недопустим. Мандат 0.2.5: фильтр по доске через filters.located
        # (массив id, см. схему и yougile_backup.py); start/end всегда заданы.
        args: dict[str, Any] = {
            "start": _bound_iso(since, EVENT_START_DEFAULT),
            "end": _bound_iso(until, _now_iso(self.clock)),
            "filters": {"action": None, "createdBy": None, "located": [board_uuid]},
            "cursor": None,
        }
        res = self._paginate_tool(
            "get_event_history",
            args,
            ("events",),
            id_field="event_id",
            dedupe_key=_event_dedupe_key,
            missing_list_code="events_key_missing",
        )
        # Сырые события сохраняются ДО нормализации отдельно.
        raw_events = list(res.items)
        res.raw_items = raw_events
        project_uuid = getattr(self.config, "project_uuid", None)
        norm = []
        scope_errors = []
        for raw in raw_events:
            issue = _event_scope_issue(raw, board_uuid, project_uuid)
            if issue is not None:
                scope_errors.append(SchemaMismatchError(issue))
                continue
            norm.append(normalize_event(raw, source_name="mcp"))
        if scope_errors:
            res.complete = False
            res.errors.extend(scope_errors)
        res.items = norm
        return res

    def get_task_history(
        self,
        task_uuid: str,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> Result:
        try:
            # Y2 (probe15): get_task_history принимает {id, start, end, cursor}.
            # Мандат 0.2.5: диапазон start/end явно ограничен всегда.
            res = self._paginate_tool(
                "get_task_history",
                {
                    "id": task_uuid,
                    "start": _bound_iso(since, EVENT_START_DEFAULT),
                    "end": _bound_iso(until, _now_iso(self.clock)),
                    "cursor": None,
                },
                ("events",),
                id_field="event_id",
                dedupe_key=_event_dedupe_key,
                missing_list_code="events_key_missing",
            )
        except self._TRANSIT_ERRORS:
            raise  # тайм-аут/недоступность/лимит — не «история отсутствует» (M3)
        except SourceError as e:
            raise ItemUnavailableError(
                f"task history {task_uuid} unavailable", item_id=task_uuid
            ) from e
        raw_events = list(res.items)
        res.raw_items = raw_events
        norm = []
        scope_errors = []
        for raw in raw_events:
            ev = normalize_event(raw, source_name="mcp")
            # Не связывать события с чужой карточкой по похожему UUID.
            if ev.task_uuid is not None and ev.task_uuid != task_uuid:
                scope_errors.append(
                    SchemaMismatchError(
                        f"task history event belongs to another card: {ev.task_uuid}"
                    )
                )
                continue
            norm.append(ev)
        if scope_errors:
            res.complete = False
            res.errors.extend(scope_errors)
        res.items = norm
        return res

    def _fetch_task_data(self, task_uuid: str) -> dict[str, Any]:
        """Полная выборка get_task_data по страницам nextCursor (мандат 0.2.5).

        Страницы отдаются от новых к старым; внутри страницы сохраняется
        исходный (хронологический) порядок. Результат объединяется без
        повторов и потерь; конфликтующие дубли одного id — ошибка покрытия,
        первая подтверждённая запись не исчезает. Пустой/неполный ответ не
        считается успешной полной выборкой.
        """
        errors: list[str] = []

        def add(code: str) -> None:
            if code not in errors:
                errors.append(code)

        raw_pages: list[dict] = []
        page_groups: list[tuple[str | None, list]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        seen_page_sigs: set[str] = set()
        complete = True
        total: int | None = None
        total_invalid = False
        total_mismatch = False
        task_raw: dict | None = None
        task_present = False
        saw_messages_key = False
        fetch_error: Exception | None = None
        while True:
            try:
                data = self.call_tool("get_task_data", {"id": task_uuid, "cursor": cursor})
            except self._TRANSIT_ERRORS as e:
                fetch_error = e
                add("card_unavailable" if not raw_pages else "chat_unavailable")
                complete = False
                break
            except PaginationIncompleteError as e:
                fetch_error = e
                add("chat_pagination_incomplete")
                complete = False
                break
            except (TotalDeclarationMismatchError, _DuplicateJSONKeyError) as e:
                fetch_error = e
                add("chat_pagination_incomplete")
                complete = False
                break
            except SourceError as e:
                fetch_error = e
                add("card_unavailable" if not raw_pages else "chat_unavailable")
                complete = False
                break
            if not isinstance(data, dict):
                fetch_error = SchemaMismatchError("get_task_data: response is not an object")
                add("card_response_invalid")
                complete = False
                break
            raw_pages.append(data)
            if "taskFullInfo" in data:
                tf = data.get("taskFullInfo")
                if isinstance(tf, dict):
                    if tf:
                        task_present = True
                        if task_raw is None:
                            task_raw = tf
                elif tf is not None:
                    add("card_response_invalid")
                    complete = False
            # Заявленный total (totalMessages / totalItems).
            for key in ("totalMessages", "totalItems"):
                if key in data and data.get(key) is not None:
                    val = data.get(key)
                    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                        if not total_invalid:
                            add("chat_total_invalid")
                        total_invalid = True
                        complete = False
                    elif total is not None and val != total:
                        if not total_mismatch:
                            add("chat_total_mismatch")
                        total_mismatch = True
                        complete = False
                    elif total is None:
                        total = val
            # Сообщения страницы: реальный сервер (probe 16.12) кладёт их только
            # внутрь taskFullInfo.messages, но поддерживаем и top-level messages
            # (приоритет top-level, fallback в taskFullInfo).
            had_messages_key = False
            msgs: Any = None
            if "messages" in data:
                had_messages_key = True
                msgs = data.get("messages")
            elif "taskFullInfo" in data:
                tf_page = data.get("taskFullInfo")
                if isinstance(tf_page, dict) and "messages" in tf_page:
                    had_messages_key = True
                    msgs = tf_page.get("messages")
            if had_messages_key:
                saw_messages_key = True
                if isinstance(msgs, list):
                    page_groups.append((cursor, msgs))
                else:
                    add("chat_messages_invalid")
                    complete = False
            nxt = data.get("nextCursor")
            if nxt is None or nxt == "":
                break
            if str(nxt) in seen_cursors or str(nxt) == str(cursor):
                add("chat_cursor_repeated")
                complete = False
                break
            sig_payload = [
                data.get("taskFullInfo"),
                data.get("messages"),
                (data.get("taskFullInfo") or {}).get("messages")
                if isinstance(data.get("taskFullInfo"), dict)
                else None,
            ]
            try:
                page_sig = hashlib.sha256(
                    json.dumps(sig_payload, sort_keys=True, ensure_ascii=False, default=str).encode()
                ).hexdigest()
            except TypeError:
                page_sig = repr(sig_payload)
            if page_sig in seen_page_sigs:
                add("chat_page_repeated")
                complete = False
                break
            seen_page_sigs.add(page_sig)
            seen_cursors.add(str(nxt))
            cursor = str(nxt)
        if task_raw is None:
            task_present = False
            if not errors:
                add("card_unavailable")
            complete = False
        # Объединение без повторов: дубли одного id с тем же содержимым
        # пропускаются, конфликтующие — ошибка покрытия (первая запись остаётся).
        confirmed_pages: list[list] = []
        seen_msgs: dict[str, str] = {}
        conflict = False
        for _cur, msgs in page_groups:
            out: list = []
            for msg in msgs:
                canon = json.dumps(msg, sort_keys=True, ensure_ascii=False, default=str)
                mid = None
                if isinstance(msg, dict):
                    mid = msg.get("id") or msg.get("messageId") or msg.get("uuid")
                key = (
                    f"id:{mid}"
                    if mid is not None and str(mid) != ""
                    else "hash:" + hashlib.sha256(canon.encode()).hexdigest()
                )
                if key in seen_msgs:
                    if seen_msgs[key] != canon and not conflict:
                        add("message_duplicate_conflict")
                        conflict = True
                        complete = False
                    continue
                seen_msgs[key] = canon
                out.append(msg)
            confirmed_pages.append(out)
        # Страницы пришли новыми→старыми; разворачиваем в хронологию.
        messages = [msg for page in reversed(confirmed_pages) for msg in page]
        if total is not None and not total_invalid and total != len(messages):
            if not total_mismatch:
                add("chat_total_mismatch")
            total_mismatch = True
            complete = False
        if not saw_messages_key and total != 0:
            add("chat_unavailable" if total is None else "chat_messages_missing")
            complete = False
        chat_bad_codes = {
            "chat_unavailable",
            "chat_pagination_incomplete",
            "chat_total_invalid",
            "chat_total_mismatch",
            "chat_messages_invalid",
            "chat_messages_missing",
            "chat_cursor_repeated",
            "chat_page_repeated",
            "message_duplicate_conflict",
        }
        chat_available = (
            task_present
            and complete
            and not any(c in errors for c in chat_bad_codes)
            and (saw_messages_key or total == 0)
            and not total_invalid
            and not total_mismatch
        )
        return {
            "task_raw": task_raw,
            "task_present": task_present,
            "messages": messages,
            "raw_pages": raw_pages,
            "complete": complete,
            "chat_available": chat_available,
            "errors": errors,
            "total": total,
            "total_invalid": total_invalid,
            "total_mismatch": total_mismatch,
            "fetch_error": fetch_error,
            "page_count": len(raw_pages),
        }

    def get_task(self, task_uuid: str) -> Task:
        fetch = self._fetch_task_data(task_uuid)
        raw = fetch["task_raw"]
        if not isinstance(raw, dict):
            err = fetch.get("fetch_error")
            if isinstance(err, self._TRANSIT_ERRORS):
                raise err
            if isinstance(err, SourceError):
                raise ItemUnavailableError(
                    f"task {task_uuid} unavailable", item_id=task_uuid
                ) from err
            raise SchemaMismatchError("get_task_data: response has no 'taskFullInfo' object")
        return normalize_task(
            raw, source_name="mcp", naive_tz=self._naive_tz, url_builder=self._url_builder
        )

    def read_card(
        self,
        card_uuid: str,
        *,
        since: datetime | None,
        until: datetime | None,
        board_uuid: str | None,
        project_uuid: str | None,
        header_version_available: bool = False,
    ) -> CardData:
        """Чтение одной карточки: карточка + чат + история + per-field coverage.

        Ошибка этой карточки фиксируется в её CardCoverage.errors и не
        выбрасывается наружу (не блокирует достоверный вывод по остальным).
        """
        cov = CardCoverage(card_uuid=card_uuid)
        cov.header_version_available = bool(header_version_available)

        def add(code: str) -> None:
            if code not in cov.errors:
                cov.errors.append(code)

        fetch = self._fetch_task_data(card_uuid)
        for code in fetch["errors"]:
            add(code)
        raw_pages = fetch["raw_pages"]
        raw_task = fetch["task_raw"]
        messages = fetch["messages"]
        task: Task | None = None
        if isinstance(raw_task, dict):
            rid = raw_task.get("id") or raw_task.get("uuid")
            if rid is not None and str(rid) != card_uuid:
                add("card_id_mismatch")
            else:
                # Проверка принадлежности project/board (если поля есть в ответе).
                board_vals, project_vals = _scope_ids(raw_task)
                scope_ok = True
                if board_uuid is not None and board_vals and board_uuid not in board_vals:
                    add("card_scope_mismatch")
                    scope_ok = False
                if (
                    project_uuid is not None
                    and project_vals
                    and project_uuid not in project_vals
                ):
                    add("card_scope_mismatch")
                    scope_ok = False
                if scope_ok:
                    cov.card_fetched = True
                    task = normalize_task(
                        raw_task,
                        source_name="mcp",
                        naive_tz=self._naive_tz,
                        url_builder=self._url_builder,
                    )
                    if isinstance(raw_task.get("description"), str):
                        cov.description_available = True
                    else:
                        add("description_unavailable")
        else:
            add("card_unavailable")
        cov.chat_available = bool(fetch["chat_available"] and cov.card_fetched)

        # История карточки за явно ограниченный интервал.
        interval_requested = since is not None and until is not None
        if not interval_requested:
            add("interval_not_requested")
        events: list[BoardEvent] = []
        raw_events: list[dict] = []
        raw_history_pages: list[dict] = []
        if cov.card_fetched:
            try:
                hres = self.get_task_history(card_uuid, since=since, until=until)
            except self._TRANSIT_ERRORS:
                add("history_unavailable")
                hres = None
            except PaginationIncompleteError:
                add("history_pagination_incomplete")
                hres = None
            except SourceError:
                add("history_unavailable")
                hres = None
            if hres is not None:
                raw_history_pages = list(hres.raw_pages)
                # Сырые события — ДО нормализации, отдельно от events.
                raw_events = list(hres.raw_items) if hres.raw_items else list(hres.items)
                events = [ev for ev in hres.items if isinstance(ev, BoardEvent)]
                history_ok = bool(hres.complete)
                if not hres.raw_pages:
                    add("history_empty_response")
                    history_ok = False
                elif not hres.complete:
                    add("history_pagination_incomplete")
                cov.history_fetched = history_ok
                # Проверка времени событий и попадания в запрошенный интервал.
                if interval_requested and history_ok:
                    since_utc = _to_utc(since)
                    until_utc = _to_utc(until)
                    outside = False
                    unverified = False
                    for ev in events:
                        if ev.timestamp is None:
                            unverified = True
                            continue
                        if since_utc is not None and ev.timestamp < since_utc:
                            outside = True
                        if until_utc is not None and ev.timestamp > until_utc:
                            outside = True
                    if unverified:
                        add("event_time_unverified")
                    if outside:
                        add("event_outside_interval")
                    cov.interval_covered = (
                        cov.history_fetched and not unverified and not outside
                    )
        return CardData(
            card_uuid=card_uuid,
            task=task,
            messages=messages,
            events=events,
            coverage=cov,
            raw_card_pages=raw_pages,
            raw_history_pages=raw_history_pages,
            raw_events=raw_events,
        )

    def list_open_tasks(self) -> Result:
        # Y2 (probe15): search_tasks фильтрует по boardId, список — в items.
        res = self._paginate_tool(
            "search_tasks", {"boardId": self.config.tasks_board_uuid}, ("items",)
        )
        res.items = [
            normalize_task(
                raw, source_name="mcp", naive_tz=self._naive_tz, url_builder=self._url_builder
            )
            for raw in res.items
        ]
        return res

    def list_stickers(self) -> Result:
        # Y2 (probe18): подтверждённый вызов {id: "", cursor: None} → 10 стикеров.
        res = self._paginate_tool(
            "list_stickers", {"id": "", "cursor": None}, ("availableStickers",)
        )
        out = []
        for raw in res.items:
            out.append(
                StickerDefinition(
                    uuid=str(raw.get("id") or ""),
                    title=str(raw.get("title") or ""),
                    values=tuple(
                        str(v.get("title") or v)
                        for v in raw.get("states") or raw.get("values") or []
                    ),
                )
            )
        res.items = out
        return res


def _bound_iso(value: datetime | None, default: str) -> str:
    """Явная граница интервала в ISO с offset (naive → Europe/Moscow)."""
    if value is None:
        return default
    if isinstance(value, datetime):
        if value.tzinfo is None:
            parsed, _ = parse_meeting_datetime(value.isoformat())
            if parsed is not None:
                value = parsed
        return value.isoformat()
    parsed, _ = parse_meeting_datetime(value)
    return parsed.isoformat() if parsed is not None else str(value)


def _now_iso(clock: Clock) -> str:
    # AGENTS.md: время только через инжектируемый Clock; datetime.now напрямую
    # запрещён hygiene-тестом вне clock-источников.
    return clock.now().replace(microsecond=0).isoformat()


def _to_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        parsed, _ = parse_meeting_datetime(value.isoformat())
        if parsed is not None:
            value = parsed
    return value.astimezone(UTC) if value.tzinfo is not None else None


def _scope_ids(obj: Any, _depth: int = 0) -> tuple[set[str], set[str]]:
    """Явные boardId/projectId из ответа (рекурсивно, на небольшую глубину)."""
    boards: set[str] = set()
    projects: set[str] = set()
    if _depth > 4 or not isinstance(obj, dict):
        return boards, projects
    for key, val in obj.items():
        if key in ("boardId", "boardUuid", "board_uuid") and isinstance(val, str) and val:
            boards.add(val)
        elif (
            key in ("projectId", "projectUuid", "project_uuid")
            and isinstance(val, str)
            and val
        ):
            projects.add(val)
        elif isinstance(val, dict):
            b, p = _scope_ids(val, _depth + 1)
            boards |= b
            projects |= p
    return boards, projects


def _event_scope_issue(
    raw: dict, board_uuid: str, project_uuid: str | None
) -> str | None:
    if not isinstance(raw, dict):
        return None
    boards, projects = _scope_ids(raw)
    if boards and board_uuid not in boards:
        return f"event belongs to another board: {sorted(boards)}"
    if project_uuid is not None and projects and project_uuid not in projects:
        return f"event belongs to another project: {sorted(projects)}"
    return None


def _parse_ts(raw: Any) -> datetime | None:
    """Совместимость: единый верифицированный парсер timeparse."""
    if not raw:
        return None
    dt, _ = parse_meeting_datetime(raw)
    return dt


def _md_from_blocks(raw: dict) -> str | None:
    """Достать markdown из страниц базы знаний YouGile (block-модель)."""
    for key in ("contentMarkdown", "markdown", "text"):
        if isinstance(raw.get(key), str):
            return raw[key]
    return None
