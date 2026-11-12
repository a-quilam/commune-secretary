"""Реальный LLM через OpenAI-совместимый API (chat/completions).

Сеть живёт только здесь (по правилам проекта — как tg/api.py). Тесты используют
httpx.MockTransport и никогда не выходят в сеть. Любая ошибка — httpx, формат
ответа, JSON, валидация схемы — превращается в LLMError: сбой модели никогда
не ломает приложение и не приводит к потере исходного текста.
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

from ..domain import Category
from .base import (
    Block,
    ClassificationResult,
    LLMClient,
    LLMError,
    MemberRef,
    PickCategoryResult,
)
from .prompts import (
    CLASSIFY_SYSTEM_PROMPT,
    CLASSIFY_USER_TMPL,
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
    return ", ".join(m.display_name for m in members) or "нет зарегистрированных"


class OpenAICompatLLM(LLMClient):
    """Клиент OpenAI-совместимого API со строгой валидацией pydantic-схем."""

    mode = "real"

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
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
        }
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
    async def classify_blocks(
        self, blocks: list[Block], members: list[MemberRef]
    ) -> ClassificationResult:
        blocks_txt = "\n\n".join(f"[{b.index}] {b.text}" for b in blocks) or "(пусто)"
        user = CLASSIFY_USER_TMPL.format(blocks=blocks_txt, members=_members_line(members))
        raw = await self._chat(CLASSIFY_SYSTEM_PROMPT + "\n\n" + STRICT_JSON_NOTE, user)
        result: ClassificationResult = await self._parse(raw, ClassificationResult)

        valid = {b.index for b in blocks}
        kept, warnings = [], list(result.warnings)
        for it in result.items:
            if it.block not in valid:
                warnings.append(f"блок {it.block} вне диапазона — игнорирую")
            else:
                kept.append(it)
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
