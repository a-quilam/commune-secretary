"""Хелпер для UX- и E2E-тестов: тестовая сессия с вопросами в repo.

Используется в tests/test_d_ux.py и остаётся для интеграционных сценариев (группа F).

 questions — список пар (source_text, llm_notes); source_text — дословный
 фрагмент протокола (первая строка станет заголовком экрана), llm_notes может
 быть пустой строкой. assignees — параллельный список адресатов
 (members.tg_user_id или None).
"""

from __future__ import annotations

from commune_secretary.clock import Clock, compute_cycle
from commune_secretary.domain import Category, Question, Session, SessionState
from commune_secretary.storage import Repo


def seed_session(
    repo: Repo,
    clock: Clock,
    questions: list[tuple[str, str]],
    assignees: list[int | None],
    session_state: str = "collecting",
) -> tuple[Session, list[Question]]:
    """Создать сессию текущего цикла и вопросы category=task.

    local_no — 1..n по порядку, owner_guess=None, assignee_name берётся из
    members (если адресат зарегистрирован). Возвращает (Session, [Question]).
    """
    if len(questions) != len(assignees):
        raise ValueError("questions и assignees должны совпадать по длине")

    bounds = compute_cycle(clock.now())
    sess = repo.find_session_by_cycle(bounds.start)
    if sess is None:
        sess = repo.create_session(
            bounds.start, bounds.end, SessionState(session_state), clock.now()
        )
    elif sess.state != SessionState(session_state):
        repo.update_session(sess.id, state=SessionState(session_state))
        sess = repo.get_session(sess.id)

    out: list[Question] = []
    for i, ((text, notes), uid) in enumerate(zip(questions, assignees, strict=True), start=1):
        assignee_name = None
        if uid is not None:
            m = repo.get_member(uid)
            assignee_name = m.display_name if m else None
        qid = repo.insert_question(
            session_id=sess.id,
            local_no=i,
            source_anchor=f"block:{i}",
            source_text=text,
            category=Category.TASK,
            assignee_id=uid,
            assignee_name=assignee_name,
            owner_guess=None,
            llm_notes=notes or None,
            at=clock.now(),
        )
        out.append(repo.get_question(qid))
    return sess, out
