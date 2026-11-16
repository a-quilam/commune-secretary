"""Маленький РЕАЛЬНЫЙ прогон строгой схемы анализа (дефект Haiku 5.5 «{}»).

НЕ часть pytest-набора: запускается вручную (сеть!). Отправляет КРОШЕЧНЫЙ
корпус (одно короткое сообщение), а не недельный: цель — проверить, что
response_format=json_schema (strict) заставляет Claude Haiku 5.5 вернуть
полный контракт ClassificationResult вместо «{}», и уложиться в лимит затрат.

Ничего в БД не пишет. Диагностика клиента (usage/cost) печатается после вызова.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time

sys.path.insert(0, ".")

from commune_secretary.domain import Member  # noqa: E402
from commune_secretary.llm.base import members_to_refs  # noqa: E402
from commune_secretary.llm.openai_compat import (  # noqa: E402
    ANALYSIS_RESPONSE_FORMAT,
    OpenAICompatLLM,
)

# Крошечный корпус: одно короткое сообщение с одной задачей. НЕ недельный корпус.
CORPUS = (
    "════════ MESSAGE 1 ════════\n"
    "Автор: Влад | 16.11.2026\n"
    "Нужно купить хлеб к пятнице.\n"
)

MEMBERS = [
    Member(tg_user_id=1, display_name="Влад", name_variants=["Владислав"]),
]


def _env(key: str) -> str:
    v = os.environ.get(key)
    if v:
        return v
    try:
        with open(".env", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith(f"{key}="):
                    return line.split("=", 1)[1].strip().strip("'\"")
    except OSError:
        pass
    return ""


async def main() -> None:
    llm = OpenAICompatLLM(
        api_base=_env("SECRETARY_LLM_API_BASE"),
        api_key=_env("SECRETARY_LLM_API_KEY"),
        model=_env("SECRETARY_LLM_MODEL"),
        timeout=90.0,
    )
    rf = ANALYSIS_RESPONSE_FORMAT
    print(f"model={llm.model_name} base={llm.api_base}")
    print(f"response_format.type={rf['type']} strict={rf['json_schema']['strict']}")
    print(f"корпус: {len(CORPUS)} символов (крошечный, НЕ недельный)")
    t0 = time.monotonic()
    try:
        result = await llm.analyze_protocol(CORPUS, members_to_refs(MEMBERS))
    except Exception as exc:
        print(f"ОТКАЗ: {type(exc).__name__}: {exc}")
        raise SystemExit(1) from None
    dt = time.monotonic() - t0
    print(f"OK: items={len(result.items)} model={result.model} за {dt:.1f}с")
    for it in result.items:
        print(f"  - {it.category.value} / owner={it.owner!r} / quote={it.quote[:60]!r}")
    # диагностика последнего ответа: HTTP/finish_reason/usage (в т.ч. cost)
    usage = re.search(r"usage=(\{.*\})", llm._last_diag)
    if usage:
        print("usage:", usage.group(1)[:500])


if __name__ == "__main__":
    asyncio.run(main())
