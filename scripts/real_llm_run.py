"""Реальный прогон GLM 5.3 Flash на историческом протоколе (задача A, пункт 12).

НЕ часть pytest-набора: запускается вручную (сеть!). Пишет отчёт в
/tmp/opencode/real_llm_run.md. Прогон зафиксирован: полный текст протокола
session_id=5, message_id=43 из data/secretary.db (3586 симв.) одним вызовом.
"""

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ".")

from commune_secretary.llm.openai_compat import OpenAICompatLLM  # noqa: E402
from commune_secretary.parser import locate_quote  # noqa: E402

with open("/tmp/opencode/historical_protocol.txt", encoding="utf-8") as f:
    TEXT = f.read()

# Участники сессии 5 (из БД): варианты имён включены, как в проде.
MEMBERS = [
    ("Эдечка", ["Эд", "Эдичка"]),
    ("Гошечка", ["Гоша", "Гоша"]),
    ("Владечка", ["Влад", "Владислав Дмитриевич Сумостброд"]),
    ("Деничка", ["Ден", "Денис"]),
    ("Алечка", ["Аля", "Анна"]),
    ("Жанна", ["ЖаннаЭдбщб"]),
    ("Рома", ["Ром"]),
    ("Аня", ["Анюта"]),
    ("Женя", ["Евгений"]),
    ("Алексей", ["Лёха", "Леша"]),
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
    from commune_secretary.domain import Member
    from commune_secretary.llm.base import members_to_refs

    refs = members_to_refs(
        [Member(tg_user_id=i, display_name=n, name_variants=v) for i, (n, v) in enumerate(MEMBERS, start=1)]
    )
    llm = OpenAICompatLLM(
        api_base=_env("SECRETARY_LLM_API_BASE"),
        api_key=_env("SECRETARY_LLM_API_KEY"),
        model=_env("SECRETARY_LLM_MODEL"),
        timeout=120.0,
    )
    t0 = time.monotonic()
    result = await llm.analyze_protocol(TEXT, refs)
    dt = time.monotonic() - t0

    lines = [
        "# Реальный прогон GLM 5.3 Flash — задача A (полный текст одним вызовом)",
        "",
        "- Источник: data/secretary.db, protocol_messages session_id=5 message_id=43",
        f"- Длина протокола: {len(TEXT)} символов",
        f"- Модель: {llm.model_name}, api_base: {llm.api_base}",
        "- Вызовов chat/completions: 1 (температура 0, response_format=json_object)",
        f"- Время: {dt:.1f} с",
        f"- Вопросов найдено: {len(result.items)}",
        f"- Warnings: {result.warnings or 'нет'}",
        "",
        "| # | категория | owner | conf | quote (дословно, из оригинала) | якорь | notes |",
        "|---|---|---|---|---|---|---|",
    ]
    for i, it in enumerate(result.items, 1):
        anchor = locate_quote(TEXT, it.quote)
        q = it.quote.replace("\n", "⏎").replace("|", "\\|")
        notes = (it.notes or "").replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| {i} | {it.category.value} | {it.owner or '—'} | {it.confidence or '—'} "
            f"| {q[:120]}{'…' if len(q) > 120 else ''} | block:{anchor} | {notes[:80]} |"
        )
    verbatim = all(it.quote in TEXT for it in result.items)
    anchored = all(locate_quote(TEXT, it.quote) is not None for it in result.items)
    lines += [
        "",
        f"- Все цитаты дословны (quote in исходник): {verbatim}",
        f"- Все якоря block:<i> восстановлены: {anchored}",
        "",
        "## Полный JSON-ответ модели",
        "",
        "```json",
    ]
    lines.append(result.model_dump_json(indent=2))
    lines.append("```")
    with open("/tmp/opencode/real_llm_run.md", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"OK: {len(result.items)} items, {dt:.1f}s, verbatim={verbatim}, anchored={anchored}")


if __name__ == "__main__":
    asyncio.run(main())
