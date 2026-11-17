"""Группа F4: ручной протокол `/protocol` (ТЗ F4, часть D).

Проверки: отсутствие LLM-вызова; отсутствие изменения состояния сессии;
актуальность ответов; сохранение ⚪ для неответивших; отсутствие повторной
публикации идентичного документа; публикация обновлённой версии; длинный
документ; частичный анализ; отсутствие анализа; корректирующая публикация
закрытой сессии.
"""

from __future__ import annotations

from commune_secretary.clock import msk
from commune_secretary.domain import Category, SessionState, Status
from commune_secretary.llm.base import AnalysisItem
from commune_secretary.llm.mock import MockLLM
from commune_secretary.renderer import (
    REPORT_CLARIFY_TITLE,
    REPORT_TITLE,
    REPORT_UNANSWERED_TITLE,
)
from tests.fake_env import make_message
from tests.test_a2_analysis import CHAT, SAMPLE, THREAD, TUE_ANALYSIS
from tests.test_s_release import make_app, register

ADMIN = 5001
USER = 5002


class CountingLLM(MockLLM):
    def __init__(self):
        super().__init__()
        self.calls = 0

    async def analyze_protocol(self, text, members):
        self.calls += 1
        return await super().analyze_protocol(text, members)


async def _seed(tmp_path, llm=None):
    app, repo, clock, api = make_app(tmp_path, admin_user_id=ADMIN, llm=llm or CountingLLM())
    register(repo, ADMIN, "Ян")
    register(repo, USER, "Влад")
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await app.handle_update(
        make_message(SAMPLE, user_id=USER, chat_id=CHAT, thread_id=THREAD, message_id=200)
    )
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())  # анализ
    return app, repo, clock, api


def _protocol_cmd(uid, update_id, session_id=None, *, message_id=None):
    text = "/protocol" if session_id is None else f"/protocol {session_id}"
    return make_message(
        text, user_id=uid, chat_id=CHAT, thread_id=THREAD,
        message_id=message_id or (update_id % 100000), update_id=update_id,
    )


def _reports(repo, sid):
    return [o for o in repo.outbox_by_session(sid) if o["kind"] in ("manual_report", "manual_report_part")]


# ==== F4-01: отсутствие LLM-вызова ====


async def test_f4_01_no_llm_call(tmp_path) -> None:
    app, repo, _clock, _api = await _seed(tmp_path)
    llm: CountingLLM = app.flow.llm  # type: ignore[assignment]
    before = llm.calls
    await app.handle_update(_protocol_cmd(ADMIN, 900001))
    assert llm.calls == before == 1, "ручной протокол не вызывает LLM"


# ==== F4-02: состояние сессии не меняется ====


async def test_f4_02_session_state_unchanged(tmp_path) -> None:
    app, repo, clock, _api = await _seed(tmp_path)
    sid = repo.active_session().id
    before = repo.get_session(sid)
    await app.handle_update(_protocol_cmd(ADMIN, 900002))
    clock.advance(hours=2)
    await app.handle_scheduled(clock.now())
    after = repo.get_session(sid)
    assert after.state is before.state is SessionState.COLLECTING
    assert after.snapshot_taken is False, "публикация 21:30 не выполнена и не отменена"
    assert after.analysis_done is True
    # статусы вопросов не сброшены
    q = repo.list_questions(sid)[0]
    repo.update_question(q.id, status=Status.DONE)
    await app.handle_update(_protocol_cmd(ADMIN, 900003))
    assert repo.get_question(q.id).status is Status.DONE


# ==== F4-03: актуальность ответов ====


async def test_f4_03_answers_are_current(tmp_path) -> None:
    app, repo, _clock, _api = await _seed(tmp_path)
    sid = repo.active_session().id
    q = next(q for q in repo.list_questions(sid) if q.assignee_name == "Ян")
    repo.update_question(q.id, status=Status.DONE, comment="хлеб куплен")
    await app.handle_update(_protocol_cmd(ADMIN, 900004))
    rep = repo.get_protocol_report(sid)
    assert "хлеб куплен" in rep["document"], "ответ участника попал в документ"


# ==== F4-04: сохранение ⚪ для неответивших ====


async def test_f4_04_placeholder_for_nonresponders(tmp_path) -> None:
    app, repo, _clock, api = await _seed(tmp_path)
    sid = repo.active_session().id
    await app.handle_update(_protocol_cmd(ADMIN, 900005))
    rep = repo.get_protocol_report(sid)
    assert "⚪" in rep["document"], "неответившие отмечены ⚪"
    assert REPORT_UNANSWERED_TITLE in rep["document"]


# ==== F4-05: нет повторной публикации идентичного документа ====


async def test_f4_05_identical_content_no_new_message(tmp_path) -> None:
    app, repo, _clock, api = await _seed(tmp_path)
    sid = repo.active_session().id
    await app.handle_update(_protocol_cmd(ADMIN, 900006))
    rep1 = repo.get_protocol_report(sid)
    n_msgs = len(api.messages(CHAT, "sendMessage"))
    await app.handle_update(_protocol_cmd(ADMIN, 900007))  # тот же контент
    rep2 = repo.get_protocol_report(sid)
    assert rep2["version"] == rep1["version"] == 1
    assert rep2["message_id"] == rep1["message_id"]
    assert len(api.messages(CHAT, "sendMessage")) == n_msgs, "новое сообщение не создано"


# ==== F4-06: публикация обновлённой версии ====


async def test_f4_06_updated_version_published(tmp_path) -> None:
    app, repo, _clock, api = await _seed(tmp_path)
    sid = repo.active_session().id
    await app.handle_update(_protocol_cmd(ADMIN, 900008))
    rep1 = repo.get_protocol_report(sid)
    q = repo.list_questions(sid)[0]
    repo.update_question(q.id, status=Status.DONE, comment="готово")
    await app.handle_update(_protocol_cmd(ADMIN, 900009))
    rep2 = repo.get_protocol_report(sid)
    assert rep2["version"] == 2, "изменённое содержимое — новая версия"
    assert rep2["content_hash"] != rep1["content_hash"]
    assert rep2["document"] != rep1["document"]
    # Изменённое содержимое: либо правка ТОГО ЖЕ сообщения (Telegram-путь), либо
    # публикация новой версии с явным номером и/или ссылкой на прежнюю.
    if rep2["message_id"] == rep1["message_id"]:
        # правка in-place: прежний id перезаписан новым текстом
        assert "готово" in api.screen_text(CHAT, rep1["message_id"])
    else:
        assert rep2["message_id"] != rep1["message_id"]
        assert "Версия" in rep2["document"]
        assert str(rep1["version"]) in rep2["document"] or "Версия 2" in rep2["document"]


# ==== F4-07: длинный документ без усечения ====


async def test_f4_07_long_document_not_truncated(tmp_path) -> None:
    app, repo, _clock, api = await _seed(tmp_path)
    sid = repo.active_session().id
    # искусственно много вопросов -> длинный документ
    for i in range(40):
        repo.insert_question(
            sid, 100 + i, f"block:{100 + i}",
            f"{i}. Очень длинный пункт номер {i} " + "подробности " * 30,
            Category.TASK, USER, "Влад",
        )
    await app.handle_update(_protocol_cmd(ADMIN, 900010))
    rep = repo.get_protocol_report(sid)
    assert rep is not None
    assert len(rep["document"]) > 4096, "документ длиннее лимита одного сообщения"
    # ничего не потеряно: полный текст уходит файлом (use_rich=off), без усечения
    docs = api.messages(CHAT, "sendDocument")
    assert docs, "длинный документ отправлен файлом"
    body = docs[-1].payload.get("document")
    assert isinstance(body, (bytes, bytearray)), "тело документа — байты"
    assert "подробности" in body.decode("utf-8")
    assert body.decode("utf-8").rstrip() == rep["document"].rstrip()


# ==== F4-08: частичный анализ — явная пометка неполноты ====


async def test_f4_08_partial_analysis_marked(tmp_path) -> None:
    class PartialLLM(MockLLM):
        async def analyze_protocol(self, text, members):
            res = await super().analyze_protocol(text, members)
            bad = AnalysisItem(quote="нет такой строки вообще", category="task")
            return res.model_copy(update={"items": [*res.items, bad]})

    app, repo, _clock, api = await _seed(tmp_path, llm=PartialLLM())
    sid = repo.active_session().id
    assert repo.latest_analysis_run(sid)["state"] == "partial"
    await app.handle_update(_protocol_cmd(ADMIN, 900011))
    rep = repo.get_protocol_report(sid)
    assert "Анализ выполнен частично" in rep["document"]
    assert REPORT_CLARIFY_TITLE in rep["document"]


# ==== F4-09: отсутствие анализа — явная пометка неполноты ====


async def test_f4_09_absent_analysis_marked(tmp_path) -> None:
    app, repo, clock, api = make_app(tmp_path, admin_user_id=ADMIN, llm=CountingLLM())
    register(repo, ADMIN, "Ян")
    register(repo, USER, "Влад")
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    sid = repo.active_session().id
    # вопросы есть (как если бы сессия собрана), но анализа не было
    repo.insert_question(sid, 1, "block:1", "Нужно купить хлеб — Ян.", Category.TASK, ADMIN, "Ян")
    await app.handle_update(_protocol_cmd(ADMIN, 900012))
    rep = repo.get_protocol_report(sid)
    assert rep is not None
    assert "не выполнялся" in rep["document"] or "неполн" in rep["document"]
    assert REPORT_TITLE in rep["document"]


# ==== F4-10: корректирующая публикация закрытой сессии ====


async def test_f4_10_corrective_for_closed_session(tmp_path) -> None:
    app, repo, clock, api = await _seed(tmp_path)
    sid = repo.active_session().id
    await app.handle_update(_protocol_cmd(ADMIN, 900013))
    rep1 = repo.get_protocol_report(sid)
    # закрываем неделю и публикуем снимок
    clock.set(msk(2026, 1, 13, 21, 30))
    await app.handle_scheduled(clock.now())
    closed = repo.get_session(sid)
    assert closed.state in (SessionState.CLOSED, SessionState.CLOSED_NO_PROTOCOL)
    # вопросы из закрытой сессии: перепубликация через адресный session_id
    if repo.list_questions(sid):
        await app.handle_update(_protocol_cmd(ADMIN, 900014, session_id=sid))
        rep2 = repo.get_protocol_report(sid)
        assert rep2 is not None
        assert rep2["version"] >= rep1["version"], "корректирующая версия не откатывает номер"
        # закрытая сессия НЕ открывается заново
        assert repo.get_session(sid).state in (SessionState.CLOSED, SessionState.CLOSED_NO_PROTOCOL)


# ==== F4-11: без вопросов — прямое сообщение D6 ====


async def test_f4_11_no_questions_message(tmp_path) -> None:
    from commune_secretary.scheduler import NO_QUESTIONS_TEXT

    app, repo, clock, api = make_app(tmp_path, admin_user_id=ADMIN, llm=CountingLLM())
    register(repo, ADMIN, "Ян")
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await app.handle_update(_protocol_cmd(ADMIN, 900015))
    texts = [c.payload.get("text") or "" for c in api.messages(CHAT, "sendMessage")]
    assert any(NO_QUESTIONS_TEXT in t for t in texts)
