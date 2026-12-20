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
import json
import os
import re
import uuid as uuid_mod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .config import SourceDiagnostics, YouGileConfig
from .errors import (
    AuthRequiredError,
    ItemUnavailableError,
    PermissionDeniedError,
    RateLimitedError,
    SchemaMismatchError,
    SourceError,
    SourceTimeoutError,
    SourceUnavailableError,
    TotalDeclarationMismatchError,
)
from .links import make_url_builder
from .models import MeetingPage, StickerDefinition, Task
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
    ):
        # §24 (M1): без явного retry — ограниченный повтор преходящих ошибок,
        # а не no-op: production-путь CLI использует from_env без retry.
        super().__init__(retry if retry is not None else _CLI_DEFAULT_RETRY)
        self._token_provider = token_provider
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
        from .source import MAX_PAGES

        items: list = []
        raw_pages: list[dict] = []
        seen_ids: set[str] = set()
        seen_raw: dict[str, Any] = {}
        conflict_ids: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        complete = True
        page_errors: list = []
        total: int | None = None  # Q5 §B: заявленный источником totalItems

        for _ in range(MAX_PAGES):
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
        else:
            complete = False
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
            pages.append(
                MeetingPage(
                    page_uuid=str(raw.get("id") or ""),
                    title=raw.get("title"),
                    created_at=_parse_ts(raw.get("createdAt")),
                    updated_at=_parse_ts(raw.get("updatedAt")),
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
        try:
            # Y2 (probe15): kb_get_page принимает {id, cursor}, не pageId/boardId.
            data = self.call_tool("kb_get_page", {"id": page_uuid, "cursor": None})
        except self._TRANSIT_ERRORS:
            raise  # тайм-аут/недоступность/лимит — не «страница отсутствует» (M3)
        except SourceError as e:
            raise ItemUnavailableError(
                f"meeting page {page_uuid} unavailable", item_id=page_uuid
            ) from e
        raw = data.get("page")
        if not isinstance(raw, dict):
            raise SchemaMismatchError("kb_get_page: response has no 'page' object")
        return MeetingPage(
            page_uuid=str(raw.get("id") or page_uuid),
            title=raw.get("title"),
            content_markdown=raw.get("content")
            if isinstance(raw.get("content"), str)
            else _md_from_blocks(raw),
            raw=raw,
        )

    def get_board_events(
        self, board_uuid: str, since: datetime | None = None, until: datetime | None = None
    ) -> Result:
        # Y2 (probe15): get_event_history — только {start, end, filters, cursor};
        # boardId недопустим («unknown arguments boardId»). Фильтр по доске не
        # передаём (формат не подтверждён); фильтрация по boardId события/карточки
        # выполняется на уровне нормализации — вне Y2 (зафиксировано).
        args: dict[str, Any] = {
            "start": since.isoformat() if since is not None else EVENT_START_DEFAULT,
            "end": until.isoformat() if until is not None else None,
            "filters": None,
            "cursor": None,
        }
        res = self._paginate_tool(
            "get_event_history",
            args,
            ("events",),
            id_field="event_id",
            dedupe_key=_event_dedupe_key,
        )
        norm = [normalize_event(e, source_name="mcp") for e in res.items]
        res.items = norm
        return res

    def get_task_history(self, task_uuid: str) -> Result:
        try:
            # Y2 (probe15): get_task_history принимает {id, start, end, cursor},
            # не taskId; history без диапазона — id + cursor.
            res = self._paginate_tool(
                "get_task_history",
                {"id": task_uuid, "cursor": None},
                ("events",),
                id_field="event_id",
                dedupe_key=_event_dedupe_key,
            )
        except self._TRANSIT_ERRORS:
            raise  # тайм-аут/недоступность/лимит — не «история отсутствует» (M3)
        except SourceError as e:
            raise ItemUnavailableError(
                f"task history {task_uuid} unavailable", item_id=task_uuid
            ) from e
        norm = [normalize_event(e, source_name="mcp") for e in res.items]
        res.items = norm
        return res

    def get_task(self, task_uuid: str) -> Task:
        try:
            # Y2 (probe15): get_task_data принимает {id, cursor}, не taskId.
            data = self.call_tool("get_task_data", {"id": task_uuid, "cursor": None})
        except self._TRANSIT_ERRORS:
            raise  # тайм-аут/недоступность/лимит — не «задача отсутствует» (M3)
        except SourceError as e:
            raise ItemUnavailableError(f"task {task_uuid} unavailable", item_id=task_uuid) from e
        raw = data.get("taskFullInfo")
        if not isinstance(raw, dict):
            raise SchemaMismatchError("get_task_data: response has no 'taskFullInfo' object")
        return normalize_task(
            raw, source_name="mcp", naive_tz=self._naive_tz, url_builder=self._url_builder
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


def _parse_ts(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


def _md_from_blocks(raw: dict) -> str | None:
    """Достать markdown из страниц базы знаний YouGile (block-модель)."""
    for key in ("contentMarkdown", "markdown", "text"):
        if isinstance(raw.get(key), str):
            return raw[key]
    return None
