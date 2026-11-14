"""Сопоставление имён из LLM-ответа с зарегистрированными участниками.

Нормализация: нижний регистр, «ё»->«е», обрезка пробелов, удаление знаков
препинания. Порядок приоритета совпадений:
  1) точное имя или известный псевдоним (display_name/all_names);
  2) ОДНОЗНАЧНОЕ префиксное совпадение (длина ≥3); несколько разных
     участников с общим префиксом — неоднозначность, никого;
  3) ОДНОЗНАЧНОЕ приближённое (Левенштейн ≤1 для коротких имён 4–5 символов,
     ≤2 для длинных ≥6); равное расстояние к разным участникам — неоднозначность,
     никого.
При неоднозначности первый кандидат НЕ выбирается: вопрос остаётся без
назначения и имя уходит в существующее уточнение личности («Кто это?»).
Python не определяет ответственного сам — только сопоставляет имя, выбранное
LLM, с Telegram ID. Работает и с domain.Member (структурная типизация):
нужны атрибуты display_name/all_names и, для resolve_owner, tg_user_id.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from .llm.base import MemberRef


def _norm(name: str) -> str:
    s = (name or "").lower().replace("ё", "е").strip()
    s = re.sub(r"[^\w\s]", " ", s, flags=re.UNICODE)
    return re.sub(r"\s+", " ", s).strip()


def _lev(a: str, b: str) -> int:
    """Расстояние Левенштейна (итеративный DP, O(len(a)*len(b)))."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _names_of(member: Any) -> list[str]:
    """Все имена участника: display_name первым, без дублей и пустых."""
    raw = getattr(member, "all_names", [])
    seq = raw() if callable(raw) else raw
    out: list[str] = [getattr(member, "display_name", "") or "", *seq]
    return [n for n in dict.fromkeys(n for n in out if n)]


def _eligible(member: Any) -> bool:
    """Защитный фильтр доступности (UX v2 §28, B05).

    Вызывающий передаёт уже отфильтрованных участников, но если у объекта есть
    атрибут membership_state и он не ACTIVE — участник пропускается: ARCHIVED и
    PENDING не участвуют в автоматическом назначении (INV-08, M14).
    """
    state = getattr(member, "membership_state", None)
    if state is None:
        return True
    # StrEnum: сравнение работает и со строкой, и с MembershipState
    return state == "active"


def match_name(name: str, members: Sequence[Any]) -> MemberRef | None:
    """Найти участника по имени. Не найдено/неоднозначно — None (никогда не бросает).

    Участники с membership_state != ACTIVE пропускаются, даже если вызывающий
    забыл отфильтровать список (защитная проверка, UX v2 §28).
    При неоднозначном совпадении (несколько РАЗНЫХ участников) возвращается
    None: первый кандидат не выбирается — работает уточнение личности.
    """
    n = _norm(name)
    if not n:
        return None
    members = [m for m in members if _eligible(m)]
    # 1) точное совпадение (имя или известный псевдоним)
    for m in members:
        for cand in _names_of(m):
            if _norm(cand) == n:
                return m
    # 2) префикс: «Владик» → «Влад»; общая длина начала ≥ 3. Неоднозначность —
    # не выбираем никого (выбор первого фактически случаен).
    prefix_best: tuple[int, Any] | None = None  # (длина совпадения, участник)
    prefix_ambiguous = False
    for m in members:
        for cand in _names_of(m):
            c = _norm(cand)
            if min(len(c), len(n)) >= 3 and (c.startswith(n) or n.startswith(c)):
                d = min(len(c), len(n))
                if prefix_best is None or d > prefix_best[0]:
                    prefix_best = (d, m)
                    prefix_ambiguous = False
                elif d == prefix_best[0] and m is not prefix_best[1]:
                    prefix_ambiguous = True
    if prefix_best is not None:
        if prefix_ambiguous:
            return None
        return prefix_best[1]
    # 3) диффузное совпадение: Левенштейн ≤ бюджета, оба имени длиной ≥ 4.
    # Бюджет зависит от длины: для коротких имён (4–5 символов) расстояние 2 —
    # это половина имени, и разные люди склеиваются (реальный дефект: «Рома» →
    # «Гоша», lev=2, задача ушла не тому). Короткие имена допускают только 1
    # правку; 2 — лишь для длинных (≥ 6), где это по-прежнему опечатка.
    # Неоднозначность: при равных минимальных расстояниях к РАЗНЫМ участникам
    # не назначаем никого (иначе выбор фактически случаен и вопрос уйдёт не тому).
    best: tuple[int, Any] | None = None
    ambiguous = False
    for m in members:
        for cand in _names_of(m):
            c = _norm(cand)
            if len(n) >= 4 and len(c) >= 4:
                d = _lev(n, c)
                if d > (1 if min(len(n), len(c)) < 6 else 2):
                    continue
                if best is None or d < best[0]:
                    best = (d, m)
                    ambiguous = False
                elif d == best[0] and m is not best[1]:
                    ambiguous = True
    if best is None or ambiguous:
        return None
    return best[1]


def resolve_owner(
    owner: str | None, owner_candidates: list[str], members: Sequence[Any]
) -> tuple[int | None, str | None]:
    """Сопоставить имя, ВЫБРАННОЕ LLM, с участником -> (tg_user_id, display_name).

    Python не выбирает ответственного сам:
    - owner задан и найден среди участников — его id;
    - owner задан, но среди участников его нет — (None, owner): исходное имя
      сохраняем дословно (включается механизм уточнения «Кто это?»);
    - owner is None — (None, None): никакого перебора owner_candidates и
      никакого fallback'а на «первого кандидата». owner_candidates — имена,
      которые модель рассмотрела и отклонила; автоназначение по ним —
      семантическое решение на Python, запрещённое контрактом.
    """
    del owner_candidates  # не используется: назначение только по выбору LLM
    if owner:
        m = match_name(owner, members)
        if m is not None:
            return getattr(m, "tg_user_id", None), m.display_name
        return None, owner
    return None, None
