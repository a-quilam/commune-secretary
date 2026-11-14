"""Реальный LLM через OpenAI-совместимый API (chat/completions).

Сеть живёт только здесь (по правилам проекта — как tg/api.py). Тесты используют
httpx.MockTransport и никогда не выходят в сеть. Любая ошибка — httpx, формат
ответа, JSON, валидация схемы — превращается в LLMError: сбой модели никогда
не ломает приложение и не приводит к потере исходного текста.

Задача A: ОДИН вызов получает ПОЛНЫЙ текст протокола; модель сама определяет
границы вопросов и возвращает дословные цитаты фрагментов. Клиент проверяет
только схему и дословность цитат (quote in text) — никакого семантического
пред-анализа на Python.
"""

from __future__ import annotations

import json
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

_FENCE_RE = re.compile(r"^```[a-zA-Z]*\s*(.*?)\s*```$", re.DOTALL)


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

    def __init__(
        self,
        api_base: str,
        api_key: str,
        model: str,
        timeout: float = 60.0,
        http: httpx.AsyncClient | None = None,
    ):
        self.api_base = api_base.rstrip("/")
        self.api_key = api_key
        self.model_name = model
        self.timeout = timeout
        self._http = http  # инъекция для тестов (MockTransport); иначе создаём сами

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

    # ---- низкоуровневый вызов ----
    async def _chat(self, system: str, user: str) -> str:
        url = f"{self.api_base}/chat/completions"
        body: dict[str, Any] = {
            "model": self.model_name,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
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
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise LLMError(f"LLM: HTTP {resp.status_code}: {e!r}") from e
        try:
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
        except Exception as e:  # некорректная структура ответа API
            raise LLMError(f"LLM: неожиданный формат ответа: {e!r}") from e
        if not isinstance(content, str):
            raise LLMError("LLM: content не строка")
        return content

    async def _parse(self, raw: str, schema: type) -> Any:
        try:
            payload = json.loads(_strip_fences(raw))
            return schema.model_validate(payload)
        except (ValueError, TypeError) as e:
            # JSONDecodeError и pydantic ValidationError — подклассы ValueError
            raise LLMError(f"LLM: невалидный JSON/схема: {e!r}") from e

    # ---- контракт LLMClient ----
    async def analyze_protocol(self, text: str, members: list[MemberRef]) -> ClassificationResult:
        """ОДИН вызов с ПОЛНЫМ текстом; цитаты проверяются на дословность.

        Строгий режим (по умолчанию): недословная/пустая/дублирующая цитата или
        усечённый JSON — ошибка анализа ЦЕЛИКОМ (LLMError, собраны все проблемы),
        а не тихое удаление отдельных вопросов. Планировщик при этом НЕ фиксирует
        успех: протокол сохранён, ни один вопрос не создан, опросы не уходят.
        Нестрогий режим (только для тестов клиента): проблемы становятся
        явными warnings, а не молчаливым удалением.
        """
        if not text or not text.strip():
            raise LLMError("LLM: пустой текст протокола")
        user = ANALYZE_USER_TMPL.format(protocol=text, members=_members_line(members))
        raw = await self._chat(ANALYZE_SYSTEM_PROMPT + "\n\n" + STRICT_JSON_NOTE, user)
        result: ClassificationResult = await self._parse(raw, ClassificationResult)

        kept, warnings, seen_quotes, problems = [], list(result.warnings), {}, []
        for idx, it in enumerate(result.items, start=1):
            problem: str | None = None
            if not (it.quote or "").strip():
                problem = f"item #{idx}: пустая цитата"
            elif it.quote not in text:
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
        raw = await self._chat(PICK_CATEGORY_SYSTEM_PROMPT + "\n\n" + STRICT_JSON_NOTE, user)
        result: PickCategoryResult = await self._parse(raw, PickCategoryResult)
        if result.category == Category.TASK:
            # «Это не задача»: pick_category по контракту возвращает только
            # decision/discussion; иное — ошибка модели, не падение приложения.
            raise LLMError("LLM: pick_category вернул task, а не decision/discussion")
        return result
