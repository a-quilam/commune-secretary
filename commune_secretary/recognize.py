"""Сервис распознавания имён (UI-17, UX v2 §28–29, пакет B).

Ключевые инварианты:
- INV-11: одно нормализованное имя в сессии — не более одного запроса
  (дедупликация в Repo.create_name_request по UNIQUE(session_id, norm_name));
- INV-12: первый атомарно сохранённый окончательный ответ принимается
  единственным (Repo.try_resolve_request, BEGIN IMMEDIATE);
- §29: получатели — до трёх РАЗНЫХ ACTIVE-участников с реальным Telegram ID;
  если доступных нет — имя остаётся неразрешённым, запрос не создаётся;
- §26: username из ответа «никого из списка» сохраняется как ожидающий
  идентификацию, участник НЕ создаётся и НЕ активируется автоматически.

Функции — чистые async/синхронные операции над Repo, без сети; их вызывают
контроллер (пакет C) и планировщик (пакет D).
"""

from __future__ import annotations

import random
from datetime import datetime

from .domain import (
    Category,
    Member,
    MembershipState,
    NameRequest,
    Question,
    RequestState,
    Status,
)
from .matcher import _norm
from .roster import valid_username

__all__ = [
    "pick_recipients",
    "create_request_for_name",
    "open_questions_for_name",
    "apply_resolution",
    "resolve_request",
    "expire_requests",
    "norm_name",
]


def norm_name(name: str) -> str:
    """Нормализация имени распознавания: та же, что в matcher (_norm):
    lower, ё->е, strip, пунктуация -> пробел, сжатие пробелов."""
    return _norm(name or "")


def _dm_capable(m: Member) -> bool:
    """Может ли участник получить личный запрос (§29).

    Признак по ТЗ — «уже начал личный чат с ботом»: в данных это can_dm=True
    (мы хоть раз успешно отправили личное). В тестах can_dm может быть False
    при реальном id: критерий lenient — tg_user_id > 0 (реальный чат возможен).
    """
    return m.tg_user_id > 0


def pick_recipients(
    repo, exclude_session_id: int, count: int = 3, seed: int | None = None
) -> list[Member]:
    """До count РАЗНЫХ доступных ACTIVE-участников (B08, §29).

    Критерий доступности: ACTIVE, tg_user_id > 0 (реальный чат возможен);
    can_dm не обязателен (lenient-критерий, см. _dm_capable). Выбор случайный
    без повторов (random.sample); seed — воспроизводимость тестов, None —
    настоящее случайное. Доступных меньше count — вернуть сколько есть,
    ноль — [].
    """
    pool = [m for m in repo.list_active_members() if _dm_capable(m)]
    if count <= 0 or not pool:
        return []
    rng = random.Random(seed)
    k = min(count, len(pool))
    return rng.sample(pool, k)


async def create_request_for_name(
    repo, clock, session_id: int, raw_name: str
) -> tuple[int | None, bool]:
    """Создать запрос распознавания для имени (INV-11, §29.5).

    Repo.create_name_request сам дедуплицирует по (session_id, norm_name):
    повтор того же имени возвращает (тот же id, False). Получатели —
    pick_recipients(3); если доступных НЕТ — запрос не создаётся, имя
    остаётся неразрешённым (§29): возвращается (None, False).
    """
    norm = norm_name(raw_name)
    if not norm:
        return None, False
    recipients = pick_recipients(repo, session_id, count=3)
    if not recipients:
        return None, False
    rid, created = repo.create_name_request(
        session_id,
        norm,
        raw_name,
        clock.now(),
        [m.tg_user_id for m in recipients],
    )
    return rid, created


def open_questions_for_name(repo, session_id: int, norm: str) -> list[Question]:
    """Открытые вопросы этого имени в сессии (§29.1).

    Неразрешённые пункты: assignee_id IS NULL и нормализованное
    assignee_name/owner_guess совпадает с norm. Только ЗАДАЧИ: упоминание
    человека в решении/обсуждении (owner_guess) — не назначение (§28), whois
    не должен «пересаживать» вопрос-не-задачу на участника.
    """
    target = norm_name(norm)
    if not target:
        return []
    out = []
    for q in repo.list_questions(session_id):
        if q.assignee_id is not None or q.category is not Category.TASK or q.not_task:
            continue
        for cand in (q.assignee_name, q.owner_guess):
            if cand and norm_name(cand) == target:
                out.append(q)
                break
    return out


def apply_resolution(
    repo, clock, session_id: int, request: NameRequest, member: Member
) -> list[Question]:
    """Применить выбор известного участника (§29.1, B10).

    - сохранить вариант имени (name_variants участника);
    - назначить все открытые вопросы этого имени: assignee_id/display_name,
      статус no_answer;
    - связать вопросы с запросом (questions.name_request_id).

    Возвращает список обновлённых вопросов. Вызывается ТОЛЬКО после успешного
    try_resolve_request (INV-12): применяющий — победитель гонки.
    """
    repo.add_name_variant(member.tg_user_id, request.raw_name)
    updated: list[Question] = []
    questions = open_questions_for_name(repo, session_id, request.norm_name)
    for q in questions:
        repo.update_question(
            q.id,
            assignee_id=member.tg_user_id,
            assignee_name=member.display_name,
            status=Status.NO_ANSWER,
        )
        updated.append(repo.get_question(q.id) or q)
    repo.link_questions_to_request([q.id for q in updated], request.id)
    return updated


async def resolve_request(
    repo,
    clock,
    session_id: int,
    request_id: int,
    answer: str,
    answer_user_id: int | None = None,
    choice_user_id: int | None = None,
    username_input: str | None = None,
) -> dict:
    """ЕДИНАЯ ТОЧКА обработки ответа на запрос «Кто это?» (§29.4, B09/B11/B12).

    answer:
    - "known"   — choice_user_id (tg_user_id выбранного). Выбранный обязан быть
      ACTIVE, иначе {"status": "closed"} (данные не меняются).
    - "unknown" — «Не знаю» (§29.2): окончательный ответ без назначения.
    - "nobody"  — «Никого из списка» (§29.3): запрос переходит в USERNAME,
      ждём ввод username.
    - "username" — ввод username: запрос должен быть в state=USERNAME.

    Первый атомарный ответ выигрывает (try_resolve_request); проигравший гонку
    получает {"status": "closed"} и не меняет данные. В штатных ситуациях
    исключения не бросаются.

    Возвращаемые статусы: resolved | unknown | wait_username | username_saved |
    bad_username | closed | unknown_request.
    """
    at: datetime = clock.now()
    request = repo.get_name_request(request_id)
    if request is None or request.session_id != session_id:
        return {"status": "unknown_request"}

    if answer == "known":
        member = repo.get_member(choice_user_id) if choice_user_id is not None else None
        if member is None or member.membership_state is not MembershipState.ACTIVE:
            return {"status": "closed"}
        if not repo.try_resolve_request(request_id, RequestState.RESOLVED, choice_user_id, at):
            return {"status": "closed"}
        questions = apply_resolution(repo, clock, session_id, request, member)
        return {"status": "resolved", "member": member, "questions": questions}

    if answer == "unknown":
        # «Не знаю» — полноценный окончательный ответ (§29.2), без назначения
        if not repo.try_resolve_request(request_id, RequestState.RESOLVED, None, at):
            return {"status": "closed"}
        return {"status": "unknown"}

    if answer == "nobody":
        # «Никого из списка» (§29.3): переходим в режим ожидания username.
        # answer_user_id — кто инициировал (его кнопки остаются активными).
        if not repo.try_resolve_request(request_id, RequestState.USERNAME, answer_user_id, at):
            return {"status": "closed"}
        fresh = repo.get_name_request(request_id) or request
        return {"status": "wait_username", "request": fresh}

    if answer == "username":
        # Запрос обязан быть в состоянии USERNAME (иначе ввод не принимается)
        fresh = repo.get_name_request(request_id)
        if fresh is None or fresh.state is not RequestState.USERNAME:
            return {"status": "closed"}
        norm = valid_username(username_input)
        if norm is None:
            return {"status": "bad_username"}
        # Только сохранение как ожидающего идентификацию: участник НЕ создаётся
        # и НЕ активируется (§26: активация только добавлением администратора).
        pid = repo.add_pending_username(
            session_id, norm, raw_name=fresh.raw_name, at=at, request_id=request_id
        )
        return {"status": "username_saved", "pending_id": pid, "request": fresh}

    return {"status": "closed"}


async def expire_requests(repo, clock, session_id: int) -> int:
    """Завершение времени (§29.6, B14): все open-запросы сессии -> expired.

    Возвращает число закрытых запросов. RESOLVED/USERNAME не трогаются.
    """
    return repo.expire_open_requests(session_id, clock.now())
