"""Группа F3: ручной анализ `/analyze` (ТЗ F3, часть C).

Проверки: разрешение суперадминистратору; отказ обычному участнику; отказ в
другом чате/топике; русская и английская форма; текстовая команда без
Telegram bot_command entity; повторная доставка update; два одновременных
вызова; ручной анализ в любой день недели; повтор после автоматической ошибки;
отсутствие нового вызова при уже обработанном неизменном корпусе; сохранение
старых ответов; отсутствие повторных опросов; независимость разных недель;
восстановление только что закрытой неудачной сессии; отсутствие смешивания
корпусов.
"""

from __future__ import annotations

import asyncio

from commune_secretary.app import parse_manual_command
from commune_secretary.clock import msk
from commune_secretary.domain import SessionState, SourceMessage, Status
from commune_secretary.llm.base import LLMError
from commune_secretary.llm.mock import MockLLM
from commune_secretary.scheduler import (
    ANALYSIS_ALREADY_RUNNING_TEXT,
    ANALYSIS_NO_PROTOCOL_TEXT,
    ANALYSIS_STRUCTURE_ERROR_TEXT,
)
from tests.fake_env import make_message
from tests.test_a2_analysis import CHAT, SAMPLE, THREAD, TUE_ANALYSIS
from tests.test_s_release import make_app, register

ADMIN = 5001
USER = 5002
TUE = msk(2026, 1, 13, 9, 0)


class CountingLLM(MockLLM):
    """MockLLM со счётчиком вызовов (детерминированно)."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    async def analyze_protocol(self, text, members):
        self.calls += 1
        return await super().analyze_protocol(text, members)


class FailLLM(MockLLM):
    def __init__(self):
        super().__init__()
        self.calls = 0

    @property
    def mode(self):
        return "real"

    async def analyze_protocol(self, text, members):
        self.calls += 1
        raise LLMError("routerai: 503 service unavailable")


async def _seed(tmp_path, llm=None, admin=ADMIN):
    app, repo, clock, api = make_app(tmp_path, admin_user_id=admin, llm=llm)
    register(repo, ADMIN, "Ян")
    register(repo, USER, "Влад")
    await app.handle_scheduled(clock.now())  # сессия
    clock.advance(hours=1)
    await app.handle_update(
        make_message(SAMPLE, user_id=USER, chat_id=CHAT, thread_id=THREAD, message_id=200)
    )
    return app, repo, clock, api


def _cmd(text, uid, update_id, *, chat_id=CHAT, thread_id=THREAD, message_id=None):
    return make_message(
        text, user_id=uid, chat_id=chat_id, thread_id=thread_id,
        message_id=message_id or update_id % 100000, update_id=update_id,
    )


def _texts(api, chat_id=CHAT):
    return [c.payload.get("text") or "" for c in api.messages(chat_id, "sendMessage")]


# ==== F3-01: разрешение суперадминистратору ====


async def test_f3_01_superadmin_allowed_any_weekday(tmp_path) -> None:
    llm = CountingLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    # среда — не вторник 12:00: ручной анализ всё равно работает
    clock.set(msk(2026, 1, 14, 15, 30))
    await app.handle_update(_cmd("/analyze", ADMIN, 800001))
    sid = repo.active_session().id
    assert llm.calls == 1
    assert repo.list_questions(sid), "вопросы созданы"
    assert any("Анализ завершён" in t for t in _texts(api))
    assert repo.get_session(sid).analysis_done is True


# ==== F3-02: отказ обычному участнику ====


async def test_f3_02_member_denied(tmp_path) -> None:
    llm = CountingLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    clock.set(TUE_ANALYSIS)
    await app.handle_update(_cmd("/analyze", USER, 800002))
    assert llm.calls == 0, "обычный участник не запускает анализ"
    assert any("только суперадминистратору" in t for t in _texts(api))
    assert repo.list_questions(repo.active_session().id) == []


# ==== F3-03: отказ в другом чате или топике ====


async def test_f3_03_wrong_chat_denied(tmp_path) -> None:
    llm = CountingLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    clock.set(TUE_ANALYSIS)
    await app.handle_update(_cmd("/analyze", ADMIN, 800003, chat_id=-999999))
    assert llm.calls == 0, "в чужом чате команда не обрабатывается"
    sid = repo.active_session().id
    assert repo.list_questions(sid) == []


async def test_f3_03b_wrong_topic_denied(tmp_path) -> None:
    llm = CountingLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    clock.set(TUE_ANALYSIS)
    await app.handle_update(_cmd("/analyze", ADMIN, 800004, thread_id=999))
    assert llm.calls == 0, "чужой топик — команда не обрабатывается"
    sid = repo.active_session().id
    assert repo.list_questions(sid) == []


# ==== F3-04: русская и английская форма ====


def test_f3_04_command_aliases() -> None:
    assert parse_manual_command("/analyze") == ("analyze", None)
    assert parse_manual_command("/анализ") == ("analyze", None)
    assert parse_manual_command("/analyze 12") == ("analyze", 12)
    assert parse_manual_command("/анализ 7") == ("analyze", 7)
    assert parse_manual_command("/protocol") == ("protocol", None)
    assert parse_manual_command("/протокол") == ("protocol", None)
    assert parse_manual_command("/протокол 5") == ("protocol", 5)
    # не команда
    assert parse_manual_command("/analyze лишний текст") is None
    assert parse_manual_command("просто текст") is None


# ==== F3-05: текстовая команда без Telegram bot_command entity ====


async def test_f3_05_text_command_without_entity(tmp_path) -> None:
    llm = CountingLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    clock.set(TUE_ANALYSIS)
    # make_message НЕ добавляет entities: команда распознаётся по тексту
    await app.handle_update(_cmd("/analyze", ADMIN, 800005))
    assert llm.calls == 1, "работает без bot_command entity"


# ==== F3-06: повторная доставка update ====


async def test_f3_06_repeated_update_no_second_run(tmp_path) -> None:
    llm = CountingLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    clock.set(TUE_ANALYSIS)
    upd = _cmd("/analyze", ADMIN, 800006, message_id=606)
    await app.handle_update(upd)
    await app.handle_update(upd)  # повторная доставка того же события
    assert llm.calls == 1, "повтор update не создаёт вторую попытку"
    sid = repo.active_session().id
    runs = repo.list_analysis_runs(sid)
    assert sum(1 for r in runs if r["trigger_kind"] == "manual") == 1


# ==== F3-07: два одновременных вызова ====


async def test_f3_07_concurrent_calls_lock(tmp_path) -> None:
    """Два РЕАЛЬНО одновременных `/analyze`: ровно один прогон, второй — «уже выполняется».

    LLM уступает управление на await, поэтому обе корутины чередуются: вторая
    застаёт флаг прогона выставленным и НЕ вызывает модель повторно.
    """

    class SlowLLM(CountingLLM):
        async def analyze_protocol(self, text, members):
            await asyncio.sleep(0)  # уступаем управление конкурирующему вызову
            return await super().analyze_protocol(text, members)

    llm = SlowLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    clock.set(TUE_ANALYSIS)
    sid = repo.active_session().id
    u1 = _cmd("/analyze", ADMIN, 800007, message_id=607)
    u2 = _cmd("/analyze", ADMIN, 800071, message_id=608)
    await asyncio.gather(app.handle_update(u1), app.handle_update(u2))
    assert llm.calls == 1, "два одновременных вызова дают ровно один прогон LLM"
    assert any(ANALYSIS_ALREADY_RUNNING_TEXT in t for t in _texts(api)), _texts(api)
    assert repo.list_questions(sid), "прогон завершился и создал вопросы"
    runs = repo.list_analysis_runs(sid)
    assert len(runs) == 1, "лишней попытки анализа не создано"


# ==== F3-08: повтор после автоматической ошибки ====


async def test_f3_08_manual_after_auto_failure(tmp_path) -> None:
    llm = FailLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())  # авто-анализ падает
    sid = repo.active_session().id
    assert llm.calls == 1 and repo.get_session(sid).analysis_done is False
    # ручной повтор другой моделью
    app.flow.llm = CountingLLM()
    clock.advance(hours=1)
    await app.handle_update(_cmd("/analyze", ADMIN, 800008))
    assert app.flow.llm.calls == 1, "ручной анализ — ровно одна новая попытка"
    assert repo.list_questions(sid), "вопросы созданы после ручного повтора"
    runs = repo.list_analysis_runs(sid)
    assert [r["state"] for r in runs] == ["failed", "complete"]


# ==== F3-09: нет нового вызова при уже обработанном неизменном корпусе ====


async def test_f3_09_no_call_on_unchanged_corpus(tmp_path) -> None:
    llm = CountingLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    clock.set(TUE_ANALYSIS)
    await app.handle_update(_cmd("/analyze", ADMIN, 800009))
    assert llm.calls == 1
    await app.handle_update(_cmd("/analyze", ADMIN, 800010))  # тот же корпус
    assert llm.calls == 1, "неизменный корпус повторно не оплачивается"


# ==== F3-10: сохранение старых ответов ====


async def test_f3_10_old_answers_preserved_on_reanalysis(tmp_path) -> None:
    llm = CountingLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    clock.set(TUE_ANALYSIS)
    await app.handle_update(_cmd("/analyze", ADMIN, 800011))
    sid = repo.active_session().id
    q = repo.list_questions(sid)[0]
    repo.update_question(q.id, status=Status.DONE, comment="сделано давно")
    # добавляем новое сообщение с новым пунктом и анализируем снова
    await app.handle_update(
        make_message("4. Нужно полить цветы — Лиза.", user_id=USER, chat_id=CHAT,
                     thread_id=THREAD, message_id=250)
    )
    clock.advance(hours=1)
    await app.handle_update(_cmd("/analyze", ADMIN, 800012))
    q2 = repo.get_question(q.id)
    assert q2.status is Status.DONE and q2.comment == "сделано давно", "прежний ответ не стёрт"
    qs = repo.list_questions(sid)
    assert any("полить цветы" in (x.source_text or "") for x in qs), "новый вопрос добавлен"


# ==== F3-11: отсутствие повторных опросов ====


async def test_f3_11_no_repeated_polls(tmp_path) -> None:
    llm = CountingLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    clock.set(TUE_ANALYSIS)
    await app.handle_update(_cmd("/analyze", ADMIN, 800013))
    sid = repo.active_session().id
    assert repo.list_questions(sid), "анализ создал вопросы"
    # фиксируем реальные доставки, отправленные при первом анализе
    before = {r["user_id"]: r["attempts"] for r in repo.list_poll_delivery(sid)}
    assert before, "первый анализ разослал личные опросы — есть что защищать"
    sent_before = [r for r in repo.list_poll_delivery(sid) if r["status"] == "sent"]
    assert sent_before, "есть подтверждённые доставки"
    # новое сообщение корпуса и повторный анализ: рассылки уже отвеченным НЕ шлём
    await app.handle_update(
        make_message("4. Нужно полить цветы — Лиза.", user_id=USER, chat_id=CHAT,
                     thread_id=THREAD, message_id=251)
    )
    clock.advance(hours=1)
    await app.handle_update(_cmd("/analyze", ADMIN, 800014))
    after = {r["user_id"]: r["attempts"] for r in repo.list_poll_delivery(sid)}
    for uid, n in before.items():
        assert after.get(uid, 0) == n, f"повторный опрос участнику {uid} не отправлялся"
    assert after == before, "набор/попытки рассылок не изменились"


# ==== F3-12: независимость разных недель ====


async def test_f3_12_weeks_independent(tmp_path) -> None:
    llm = CountingLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    clock.set(TUE_ANALYSIS)
    await app.handle_update(_cmd("/analyze", ADMIN, 800015))
    first_sid = repo.active_session().id
    first_texts = {q.source_text for q in repo.list_questions(first_sid)}
    assert first_texts
    # закрываем неделю; при старте нового цикла сессионные данные старые
    # очищаются (правило 6 «сессионность»)
    clock.set(msk(2026, 1, 13, 21, 30))
    await app.handle_scheduled(clock.now())
    clock.set(msk(2026, 1, 13, 22, 0, 5))
    await app.handle_scheduled(clock.now())
    second = repo.active_regular_session()
    assert second is not None and second.id != first_sid
    await app.handle_update(
        make_message("1. Нужно купить соль — Ян.", user_id=USER, chat_id=CHAT,
                     thread_id=THREAD, message_id=260)
    )
    clock.advance(hours=1)
    await app.handle_update(_cmd("/analyze", ADMIN, 800016))
    second_texts = {q.source_text for q in repo.list_questions(second.id)}
    assert second_texts, "новая неделя проанализирована"
    assert not (second_texts & first_texts), "корпуса недель не смешиваются"
    assert "Нужно купить соль" in " ".join(second_texts)


# ==== F3-13: восстановление только что закрытой неудачной сессии ====


async def test_f3_13_recover_just_closed_failed_session(tmp_path) -> None:
    llm = FailLLM()
    app, repo, clock, api = await _seed(tmp_path, llm=llm)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())  # авто-анализ падает
    old_sid = repo.active_session().id
    # закрываем неделю (неудачно); нового цикла ещё НЕТ (окно восстановления)
    clock.set(msk(2026, 1, 13, 21, 30))
    await app.handle_scheduled(clock.now())
    assert repo.get_session(old_sid).state.value in ("closed", "closed_no_protocol")
    assert repo.active_regular_session() is None, "между дедлайном и стартом цикла активной сессии нет"
    app.flow.llm = CountingLLM()
    await app.handle_update(_cmd("/analyze", ADMIN, 800017))
    assert repo.list_questions(old_sid), "старая неудачная сессия восстановлена по умолчанию"
    assert repo.get_session(old_sid).state.value == "collecting"
    runs = repo.list_analysis_runs(old_sid)
    assert [r["trigger_kind"] for r in runs] == ["automatic", "manual"]
    assert runs[-1]["state"] == "complete"


# ==== F3-14: отсутствие смешивания корпусов (адресный session_id) ====


def _store_message(repo, session_id: int, message_id: int, text: str, user_id: int = USER) -> None:
    """Прямая запись сообщения в корпус сессии (адресная проверка)."""
    repo.upsert_protocol_message(
        session_id,
        SourceMessage(
            chat_id=CHAT,
            message_id=message_id,
            thread_id=THREAD,
            user_id=user_id,
            user_name="Влад",
            is_bot=False,
            date=msk(2026, 1, 6, 23, 0),
            edited=False,
            edit_date=None,
            kind="text",
            text=text,
        ),
        1.0,
        msk(2026, 1, 6, 23, 0),
    )


async def test_f3_14_addressed_session_no_mixing(tmp_path) -> None:
    """`/analyze <id>` разбирает ТОЛЬКО корпус указанной сессии.

    Две независимые сессии с разными текстами: адресуем первую. Если бы анализ
    взял корпус «текущей»/чужой сессии, в вопросах первой появился бы маркер
    второй (и наоборот). Обе сессии — действующие (COLLECTING), значит их данные
    не удаляются очисткой завершённых сессий.
    """
    llm = CountingLLM()
    app, repo, clock, api = make_app(tmp_path, admin_user_id=ADMIN, llm=llm)
    register(repo, ADMIN, "Ян")
    register(repo, USER, "Влад")
    # сессия A: уникальный маркер «хлеб»
    sa = repo.create_session(
        msk(2026, 1, 6, 22, 0), msk(2026, 1, 13, 21, 30), SessionState.COLLECTING, clock.now()
    )
    _store_message(repo, sa.id, 300, "1. Нужно купить хлеб в магазине — Влад.")
    # сессия B: уникальный маркер «соль»
    sb = repo.create_session(
        msk(2026, 1, 6, 22, 0), msk(2026, 1, 13, 21, 30), SessionState.COLLECTING, clock.now()
    )
    _store_message(repo, sb.id, 301, "1. Нужно купить соль по дороге — Влад.")
    clock.set(TUE_ANALYSIS)
    await app.handle_update(_cmd(f"/analyze {sa.id}", ADMIN, 800018))
    a_texts = {q.source_text for q in repo.list_questions(sa.id)}
    b_texts = {q.source_text for q in repo.list_questions(sb.id)}
    assert a_texts, "адресованный анализ разобрал сессию A"
    assert b_texts == set(), "сессия B не разбиралась: её корпус не смешан"
    assert any("хлеб" in t for t in a_texts), "в A — только её текст"
    assert all("соль" not in t for t in a_texts), "корпус чужой сессии не приписан"
    # повторный адресный разбор B не «съедает» A
    await app.handle_update(_cmd(f"/analyze {sb.id}", ADMIN, 800019))
    a2 = {q.source_text for q in repo.list_questions(sa.id)}
    b2 = {q.source_text for q in repo.list_questions(sb.id)}
    assert a2 == a_texts, "корпус A не изменился после анализа B"
    assert any("соль" in t for t in b2), "в B — только её текст"
    assert all("хлеб" not in t for t in b2)


# ==== F3-15: пустой корпус — понятный отказ ====


async def test_f3_15_no_corpus_message(tmp_path) -> None:
    llm = CountingLLM()
    app, repo, clock, api = make_app(tmp_path, admin_user_id=ADMIN, llm=llm)
    register(repo, ADMIN, "Ян")
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    await app.handle_update(_cmd("/analyze", ADMIN, 800019))
    assert llm.calls == 0
    assert any(ANALYSIS_NO_PROTOCOL_TEXT in t for t in _texts(api))


# ==== F3-16: структурная ошибка — явный текст ====


async def test_f3_16_structure_error_text(tmp_path) -> None:
    class AllBadLLM(MockLLM):
        async def analyze_protocol(self, text, members):
            from commune_secretary.llm.base import AnalysisItem, ClassificationResult

            return ClassificationResult(
                items=[AnalysisItem(quote="нет такой строки вообще", category="task")],
                model="bad",
            )

    app, repo, clock, api = await _seed(tmp_path, llm=AllBadLLM())
    clock.set(TUE_ANALYSIS)
    await app.handle_update(_cmd("/analyze", ADMIN, 800020))
    assert any(ANALYSIS_STRUCTURE_ERROR_TEXT in t for t in _texts(api)), _texts(api)
