"""Реальный LLM через OpenAI-совместимый API (chat/completions).

Сеть живёт только здесь (по правилам проекта — как tg/api.py). Тесты используют
httpx.MockTransport и никогда не выходят в сеть. Любая ошибка — httpx, формат
ответа, JSON, валидация схемы — превращается в LLMError: сбой модели никогда
не ломает приложение и не приводит к потере исходного текста.

Задача A: ОДИН вызов получает ПОЛНЫЙ недельный корпус; модель сама определяет
границы вопросов и возвращает дословные цитаты фрагментов. Клиент проверяет
только схему и дословность цитат (quote in text) — никакого семантического
пред-анализа на Python.

Ответ анализа запрашивается СТРОГОЙ JSON-схемой (response_format=json_schema,
strict): реальный дефект 16.11.2026 — Claude Haiku 5.5 на free-form
response_format=json_object отвечал HTTP 200, finish_reason=stop и «{}» (11
выходных токенов), хотя контракт требовал items. Строгая схема передаёт
провайдеру полный контракт ClassificationResult (все поля required,
nullable-поля — union с null, additionalProperties=false на каждом уровне),
поэтому «{}» физически не может быть сгенерирован. pick_category остаётся на
json_object (вне зоны правки).

Диагностика ответа: клиент НЕ фабрикует ответ и НЕ подменяет невалидный «{}» на
пустой список. Вместо этого он разбирает ЛЮБУЮ легитимную форму content
(строка, список частей, reasoning-only), логирует HTTP-статус, finish_reason,
структуру choice/message, длины content/reasoning, usage и текст ошибки
валидации — без ключей, заголовков и полного текста протокола. Пустой или
усечённый ответ -> явная LLMError; корпус сохраняется вызывающим.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx

from ..domain import Category
from .base import (
    ClassificationResult,
    LLMClient,
    LLMError,
    MemberRef,
    PickCategoryResult,
)
from .prompts import (
    ANALYZE_SYSTEM_PROMPT,
    ANALYZE_USER_TMPL,
    PICK_CATEGORY_SYSTEM_PROMPT,
    PICK_CATEGORY_USER_TMPL,
    STRICT_JSON_NOTE,
)

log = logging.getLogger("secretary.llm")

_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*(.*?)\s*```$", re.DOTALL)


def analysis_json_schema() -> dict[str, Any]:
    """JSON Schema ответа анализа для strict structured outputs.

    Полный контракт ClassificationResult, как его видит модель: все поля
    перечислены в required (strict-режим не допускает умолчаний),
    nullable-поля — union с null, additionalProperties=false на КАЖДОМ
    уровне вложенности. Ключевые слова-ограничения (minimum/maxLength/
    pattern/format/default) намеренно НЕ используются: часть провайдеров
    (Anthropic) отклоняет неизвестные ограничения; диапазоны значений
    проверяет pydantic при разборе ответа.
    """
    item_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "quote",
            "category",
            "owner",
            "owner_candidates",
            "confidence",
            "notes",
        ],
        "properties": {
            "quote": {
                "type": "string",
                "description": "дословный фрагмент исходного протокола",
            },
            "category": {
                "type": "string",
                "enum": [c.value for c in Category],
                "description": "task | decision | discussion",
            },
            "owner": {
                "type": ["string", "null"],
                "description": (
                    "ответственный: имя из списка участников либо из текста; "
                    "null — по тексту определить нельзя"
                ),
            },
            "owner_candidates": {
                "type": "array",
                "items": {"type": "string"},
                "description": "рассмотренные, но отклонённые кандидаты; не для назначения",
            },
            "confidence": {"type": ["number", "null"], "description": "0.0..1.0 или null"},
            "notes": {"type": ["string", "null"], "description": "примечание модели или null"},
        },
    }
    return {
        "type": "object",
        "additionalProperties": False,
        # Только поля, которые объявлены промптом: model в схеме НЕ участвует
        # (его всё равно перезаписывает клиент), а strict-режим не разрешает
        # свойства вне required — лишний required-ключ вынуждал бы модель
        # угадывать служебное поле.
        "required": ["items", "warnings"],
        "properties": {
            "items": {"type": "array", "items": item_schema},
            "warnings": {
                "type": "array",
                "items": {"type": "string"},
                "description": "замечания модели о тексте (может быть пустым)",
            },
        },
    }


# response_format анализа: строгая схема (strict) — «{}» невозможен по построению
ANALYSIS_RESPONSE_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "ClassificationResult",
        "strict": True,
        "schema": analysis_json_schema(),
    },
}

# response_format прочих вызовов (pick_category): вне зоны правки — как было
JSON_OBJECT_RESPONSE_FORMAT: dict[str, Any] = {"type": "json_object"}


def _strip_fences(raw: str) -> str:
    """Убрать markdown-заборы ```json ... ```, если модель их добавила."""
    s = (raw or "").strip()
    m = _FENCE_RE.match(s)
    return m.group(1).strip() if m else s


def _members_line(members: list[MemberRef]) -> str:
    """Имя + варианты каждого участника: модель матчит имена по этому списку."""
    if not members:
        return "нет зарегистрированных"
    rows = []
    for m in members:
        variants = [n for n in dict.fromkeys([m.display_name, *m.all_names]) if n]
        rows.append(
            m.display_name if len(variants) == 1 else f"{m.display_name} ({', '.join(variants)})"
        )
    return "; ".join(rows)


def _content_of(message: dict) -> tuple[str, str, str]:
    """Достать текст ответа из message в любой легитимной форме.

    Возвращает (content, content_type, reasoning_len_note). Поддерживает:
      * content: строка — обычный ответ;
      * content: список частей (structured parts) — конкатенация .text;
      * content: None/пусто при наличии reasoning_content — ТОЛЬКО reasoning
        (без текстового ответа): content пуст, но факт фиксируется;
      * reasoning_content / reasoning (строка) — учитывается для диагностики.
    Ничего не выдумывает: если текстового ответа нет, возвращает "".
    """
    content = message.get("content")
    if isinstance(content, str):
        text = content
        ctype = "str"
    elif isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                t = part.get("text")
                if isinstance(t, str):
                    parts.append(t)
            elif isinstance(part, str):
                parts.append(part)
        text = "".join(parts)
        ctype = "list"
    elif content is None:
        text = ""
        ctype = "none"
    else:
        raise LLMError(f"LLM: content неизвестного типа: {type(content).__name__}")
    reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
    if not isinstance(reasoning, str):
        reasoning = str(reasoning)
    note = f"reasoning_chars={len(reasoning)}" if reasoning else "reasoning=none"
    return text, ctype, note


class OpenAICompatLLM(LLMClient):
    """Клиент OpenAI-совместимого API со строгой валидацией pydantic-схем."""

    mode = "real"

    # Модели, не принимающие параметр temperature (RouterAI: Claude Haiku 5.5 —
    # 400 sampling temperature may only be set to 1). Для остальных моделей
    # temperature передаётся как прежде (GLM: 0.0 — воспроизводимость).
    NO_TEMPERATURE_PREFIXES = ("anthropic/",)

    # Контроль ответа анализа: не отбрасывать items-молча, а требовать честный
    # полный ответ (см. analyze_protocol). Отключается только в тестах клиента.
    strict_analysis = True

    # Ограничение выхода по умолчанию. Claude Haiku 5.5 тратит основную часть
    # лимита на reasoning (реальный прогон: 10999 completion из них 6626
    # reasoning) — низкий/провайдерский дефолт обрезает ответ и даёт «{}».
    # Явный щедрый max_tokens НЕ отключает reasoning (по ТЗ), лишь снимает обрезку.
    DEFAULT_MAX_TOKENS = 16000

    def __init__(
        self,
        api_base: str,
        api_key: str,
        model: str,
        timeout: float = 60.0,
        http: httpx.AsyncClient | None = None,
        max_tokens: int | None = None,
    ):
        self.api_base = api_base.rstrip("/")
        self.api_key = api_key
        self.model_name = model
        self.timeout = timeout
        self._http = http  # инъекция для тестов (MockTransport); иначе создаём сами
        self.max_tokens = max_tokens if max_tokens and max_tokens > 0 else self.DEFAULT_MAX_TOKENS
        self._owns_http = False
        self._last_diag = ""  # диагностика последнего разобранного ответа

    def _sampling_params(self) -> dict[str, Any]:
        """Параметры сэмплирования, допустимые для данной модели."""
        if self.model_name.startswith(self.NO_TEMPERATURE_PREFIXES):
            return {}
        return {"temperature": 0.0}

    async def _client(self) -> httpx.AsyncClient:
        """Собственный клиент с trust_env: HTTPS_PROXY из окружения применяется
        (RouterAI через локальный прокси при systemd-запуске — см. README)."""
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self.timeout)
            self._owns_http = True
        return self._http

    async def aclose(self) -> None:
        """Закрыть собственный httpx-клиент (инъектированный не трогаем)."""
        if self._owns_http and self._http is not None:
            try:
                await self._http.aclose()
            finally:
                self._http = None
                self._owns_http = False

    # ---- низкоуровневый вызов ----
    async def _chat(
        self,
        system: str,
        user: str,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        """Один chat/completions. Возвращает content; при некорректном/пустом
        ответе бросает LLMError с диагностикой (никогда не возвращает «{}»).

        response_format: None — строгая JSON-схема анализа (ANALYSIS_RESPONSE_FORMAT);
        явный dict — свой формат (pick_category остаётся на json_object).
        """
        url = f"{self.api_base}/chat/completions"
        body: dict[str, Any] = {
            "model": self.model_name,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": (
                ANALYSIS_RESPONSE_FORMAT if response_format is None else response_format
            ),
            "max_tokens": self.max_tokens,
        }
        body.update(self._sampling_params())
        headers = {"Authorization": f"Bearer {self.api_key}"}
        try:
            if self._http is not None:
                resp = await self._http.post(url, json=body, headers=headers)
            else:
                client = await self._client()
                resp = await client.post(url, json=body, headers=headers)
        except (httpx.HTTPError, OSError) as e:
            from ..neterr import net_err

            raise LLMError(net_err("LLM chat/completions", e)) from e
        if resp.status_code >= 400:
            # тело ошибки может содержать подсказку провайдера; ключ/заголовки не логируем
            raise LLMError(
                f"LLM: HTTP {resp.status_code}: {_snippet(resp.text)} (model={self.model_name})"
            )
        try:
            data = resp.json()
        except (ValueError, TypeError) as e:
            raise LLMError(
                f"LLM: ответ не JSON (HTTP {resp.status_code}, {len(resp.content)} байт): {e!r}"
            ) from e
        content, diag = self._extract(data, resp.status_code)
        self._last_diag = diag
        if not content.strip():
            # пустой/усечённый ответ: модель не вернула текста (часто finish_reason=length
            # при исчерпании max_tokens на reasoning). НЕ подменяем на «{}»/«items»: честный отказ.
            raise LLMError(f"LLM: пустой content ответа — {diag}")
        return content

    def _extract(self, data: Any, status: int) -> tuple[str, str]:
        """Разобрать ответ API с безопасной диагностикой. Возвращает (content, diag).

        Логирует структуру ответа (без ключей/заголовков/полного текста): HTTP-статус,
        finish_reason, ключи choice/message, тип и длину content, длину reasoning, usage.
        """
        if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
            raise LLMError(f"LLM: неожиданный формат ответа (HTTP {status}): нет choices")
        choice = data["choices"][0]
        if not isinstance(choice, dict):
            raise LLMError(f"LLM: choice не объект (HTTP {status})")
        message = choice.get("message")
        if not isinstance(message, dict):
            raise LLMError(
                f"LLM: нет message в choice (HTTP {status}, choice_keys={sorted(choice.keys())})"
            )
        content, ctype, reasoning_note = _content_of(message)
        finish = choice.get("finish_reason")
        usage = data.get("usage") or {}
        diag = (
            f"HTTP {status} finish_reason={finish} content_type={ctype} "
            f"content_chars={len(content)} {reasoning_note} "
            f"message_keys={sorted(message.keys())} usage={usage}"
        )
        level = logging.WARNING if not content.strip() else logging.INFO
        log.log(level, "LLM ответ: model=%s %s", self.model_name, diag)
        return content, diag

    async def _parse(self, raw: str, schema: type, diag: str = "") -> Any:
        stripped = _strip_fences(raw)
        try:
            payload = json.loads(stripped)
        except (ValueError, TypeError) as e:
            # JSONDecodeError — подкласс ValueError. Тело не логируем (может быть
            # большим/чувствительным) — только длину и позицию ошибки.
            raise LLMError(
                f"LLM: невалидный JSON (chars={len(raw)}): {e!r} — {diag}".rstrip()
            ) from e
        if payload == {} or (isinstance(payload, dict) and not payload):
            # модель вернула пустой объект «{}»: НЕ подменяем на items=[].
            raise LLMError(
                f"LLM: модель вернула пустой JSON «{{}}» вместо схемы ({schema.__name__}) — {diag}".rstrip()
            )
        try:
            return schema.model_validate(payload)
        except ValueError as e:  # pydantic.ValidationError
            raise LLMError(
                f"LLM: невалидная схема ({schema.__name__}): {e!r} — {diag}".rstrip()
            ) from e

    # ---- контракт LLMClient ----
    async def analyze_protocol(self, text: str, members: list[MemberRef]) -> ClassificationResult:
        """ОДИН вызов с ПОЛНЫМ корпусом; цитаты проверяются на дословность.

        Строгий режим (по умолчанию): недословная/пустая/дублирующая цитата или
        усечённый JSON — ошибка анализа ЦЕЛИКОМ (LLMError, собраны все проблемы),
        а не тихое удаление отдельных вопросов. Планировщик при этом НЕ фиксирует
        успех: корпус сохранён, ни один вопрос не создан, опросы не уходят.
        Нестрогий режим (только для тестов клиента): проблемы становятся
        явными warnings, а не молчаливым удалением.

        Дословность проверяется по ИСХОДНОМУ тексту корпуса (без служебных
        границ/метаданных) — ровно тот же критерий, что у планировщика, поэтому
        ответ не может пройти клиент и упасть в scheduler (и наоборот).
        """
        if not text or not text.strip():
            raise LLMError("LLM: пустой текст протокола")
        # Цитаты проверяются по ИСХОДНОМУ тексту: служебные границы/метаданные
        # корпуса («MESSAGE <id>», «Автор: …») не являются исходником и не могут
        # попасть в цитату. Модуль ingest не импортируется на уровне модуля,
        # чтобы LLM-слой оставался независимым от сборки корпуса.
        from ..ingest import strip_corpus_envelope

        source = strip_corpus_envelope(text)
        user = ANALYZE_USER_TMPL.format(protocol=text, members=_members_line(members))
        # Строгая JSON-схема (json_schema, strict): провайдер обязан вернуть
        # полный контракт ClassificationResult — пустой «{}» при strict
        # структурно невозможен (реальный дефект Haiku 5.5 16.11.2026).
        raw = await self._chat(ANALYZE_SYSTEM_PROMPT + "\n\n" + STRICT_JSON_NOTE, user)
        result: ClassificationResult = await self._parse(raw, ClassificationResult, self._last_diag)
        return self._validate_quotes(result, source)

    def _validate_quotes(self, result: ClassificationResult, source: str) -> ClassificationResult:
        """Строгая проверка дословности цитат по ИСХОДНОМУ тексту корпуса.

        Возвращает результат с отфильтрованными items; при любой проблеме в
        строгом режиме бросает LLMError целиком (молчаливого удаления нет).
        """
        kept, warnings, seen_quotes, problems = [], list(result.warnings), {}, []
        for idx, it in enumerate(result.items, start=1):
            problem: str | None = None
            if not (it.quote or "").strip():
                problem = f"item #{idx}: пустая цитата"
            elif it.quote not in source:
                problem = f"item #{idx}: цитата не найдена дословно в протоколе: {it.quote[:60]!r}"
            elif it.quote in seen_quotes:
                problem = (
                    f"item #{idx}: дублирующая цитата (уже item #{seen_quotes[it.quote]}):"
                    f" {it.quote[:60]!r}"
                )
            if problem is None:
                seen_quotes[it.quote] = idx
                kept.append(it)
            else:
                problems.append(problem)
                warnings.append(f"{problem} — игнорирую")
        if problems and self.strict_analysis:
            # ни один item не «прощается» молча: ответ не принимается частично
            raise LLMError(
                "LLM: структурно неполный ответ — "
                + "; ".join(problems)
                + " — ответ не принят, опросы не рассылаются"
            )
        return result.model_copy(
            update={"items": kept, "warnings": warnings, "model": self.model_name}
        )

    async def pick_category(self, text: str, members: list[MemberRef]) -> PickCategoryResult:
        user = PICK_CATEGORY_USER_TMPL.format(text=text, members=_members_line(members))
        # pick_category вне зоны правки response_format: остаётся json_object.
        raw = await self._chat(
            PICK_CATEGORY_SYSTEM_PROMPT + "\n\n" + STRICT_JSON_NOTE,
            user,
            response_format=JSON_OBJECT_RESPONSE_FORMAT,
        )
        result: PickCategoryResult = await self._parse(raw, PickCategoryResult, self._last_diag)
        if result.category == Category.TASK:
            # «Это не задача»: pick_category по контракту возвращает только
            # decision/discussion; иное — ошибка модели, не падение приложения.
            raise LLMError("LLM: pick_category вернул task, а не decision/discussion")
        return result


def _snippet(text: str, limit: int = 300) -> str:
    """Короткая выдержка тела ошибки HTTP (без обрезки посреди ключей)."""
    s = (text or "").strip().replace("\n", " ")
    return s[:limit]
