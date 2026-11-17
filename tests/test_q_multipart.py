"""Группа Q: регрессии живых дефектов GorSec и архитектуры недельного корпуса.

Q1  Корпус: собираются ВСЕ сообщения людей целевого топика (многочастный
    протокол, дополнения, короткие реплики), хронологически, дословно.
Q2  Окно вт 22:00 — ср 06:00: проверка ПРИСУТСТВИЯ протокола (шапка с датой)
    подавляет напоминание; напоминание уходит ровно один раз.
Q3  Полный цикл: ОДИН вызов LLM на весь недельный корпус, один анализ на
    сессию, ни одного вызова до вт 12:00, идемпотентность к дублям update,
    правкам и перезапуску.
Q4  Итоговый документ строится по ВСЕМУ корпусу (исходный текст сохранён).
Q5  Ответы модели (Claude Haiku 5.5 и прочие): отсутствие items, пустой
    content, reasoning-only, битый/усечённый JSON, «{}» — честная LLMError с
    диагностикой; валидный структурированный ответ принимается.
Q6  Отказ анализа не рассылает личные опросы.
Q7  Изоляция тестового режима: корпус тестового топика не смешивается с
    недельным корпусом.
Q8  Ответственный: имя, не сопоставимое с участниками, никому не назначается.
Q9  Кнопка «Назад» на экране «Моё имя» ведёт на главную (был self-loop).

Без сети: FakeApi + FakeClock + MockLLM; клиент LLM — httpx.MockTransport.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, compute_cycle, msk
from commune_secretary.config import Settings
from commune_secretary.domain import SessionState
from commune_secretary.ingest import (
    build_corpus,
    has_protocol_heading_in_window,
    strip_corpus_envelope,
)
from commune_secretary.llm.base import LLMError
from commune_secretary.llm.mock import MockLLM
from commune_secretary.llm.openai_compat import OpenAICompatLLM
from commune_secretary.matcher import match_name
from commune_secretary.parser import extract_blocks, starts_with_protocol_heading
from commune_secretary.renderer import preserve_check
from commune_secretary.storage import Repo, connect, iso
from tests.fake_env import (
    FakeApi,
    make_edited_message,
    make_message,
    mk_member,
)

CHAT = -1002000
THREAD = 55
TEST_CHAT = -1009999
TEST_THREAD = 77
INITIATOR = 999

TUE_START = msk(2026, 1, 6, 22, 0, 5)  # вторник 22:00 — старт цикла
TUE_ANALYSIS = msk(2026, 1, 13, 12, 0, 5)  # следующий вторник 12:00 — анализ
TUE_DEADLINE = msk(2026, 1, 13, 21, 30, 0)

# Собрание 1 (шапка с датой — как реальный GorSec-протокол) и его вторая часть.
MEETING_A = """СОБРАНИЕ 20.04.26

Присутствовали: Ян, Влад
Секретарь: Ян

1. Домофон. Влад купил защёлку, установить планирует в воскресенье; нужен новый
уплотнитель и, возможно, доводчик.

2. Кухня. Кран капает уже две недели, Влад обещал поменять прокладку в выходные.

3. Светильник в коридоре мигает, Влад посмотрит проводку до пятницы.
"""

MEETING_A_PART2 = """Механизм залога: стоимость комбика покрывает три месяца жизни в
коммуне, дальше он переходит во владение коммуны окончательно.

4. Нужно разобрать короб в кладовке — Влад займётся в субботу.
"""

MEETING_B = """СОБРАНИЕ 27.04.26

Присутствовали: Ян, Влад

1. Нужно купить лампы в коридор — Ян купит к пятнице.
"""

CHATTER = "ахаха, ну вы даёте"


def make_app(tmp_path, now=None, llm=None, **extra) -> tuple[App, Repo, FakeClock, FakeApi]:
    clock = FakeClock(now or TUE_START)
    api = FakeApi()
    base = dict(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=str(tmp_path / "q.db"),
        tz="Europe/Moscow",
        llm_mode="mock",
        llm_api_base="",
        llm_api_key="",
        llm_model="mock",
        llm_timeout=30,
        use_rich="off",
        live_confirmed=False,
        log_level="ERROR",
    )
    base.update(extra)
    settings = Settings(**base)
    repo = Repo(connect(settings.db_path))
    app = App(settings, repo, api, clock, llm or MockLLM())
    return app, repo, clock, api


def make_tapp(tmp_path, **extra) -> tuple[App, Repo, FakeClock, FakeApi]:
    return make_app(
        tmp_path,
        now=TUE_ANALYSIS,
        test_chat_id=TEST_CHAT,
        test_thread_id=TEST_THREAD,
        test_initiator_id=INITIATOR,
        **extra,
    )


def register(app: App, uid: int, name: str, uname: str | None = None) -> None:
    app.repo.upsert_member(mk_member(uid, name, uname), datetime.now(tz=UTC))


async def send_group(app: App, text: str, mid: int, uid: int = 5001, at=None) -> None:
    """Сообщение в целевой топик; `at` — момент отправки (по умолчанию — часы FakeClock)."""
    date = int((at or app.clock.now()).timestamp())
    await app.handle_update(
        make_message(
            text, user_id=uid, chat_id=CHAT, thread_id=THREAD, message_id=mid, date=date
        )
    )


def corpus_of(repo: Repo, session_id: int):
    """Недельный корпус сессии — из сохранённых сообщений (как планировщик)."""
    return build_corpus(repo.list_chronological_messages(session_id))


def _row(mid: int, text: str, date: str | None = None, uid: int = 5001, bot: bool = False) -> dict:
    return {
        "message_id": mid,
        "chat_id": CHAT,
        "candidate_score": 0.5,
        "payload": {
            "text": text,
            "user_id": uid,
            "user_name": f"U{uid}",
            "is_bot": bot,
            "date": date,
        },
    }


class SpyTextLLM(MockLLM):
    """MockLLM, запоминающий текст каждого вызова analyze_protocol."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []

    async def analyze_protocol(self, text, refs):
        self.calls.append(text)
        return await super().analyze_protocol(text, refs)


class RealFailLLM(MockLLM):
    """«Реальная» LLM, падающая сетевой ошибкой."""

    calls = 0

    @property
    def mode(self):
        return "real"

    async def analyze_protocol(self, text, refs):
        RealFailLLM.calls += 1
        raise LLMError("routerai: 503 service unavailable")


# ==== Q1: корпус — все сообщения людей, хронологически, дословно ====


def test_q1_corpus_includes_all_human_messages_in_chronology():
    """Все сообщения людей попадают в корпус; порядок — дата, затем message_id."""
    msgs = [
        _row(30, CHATTER, "2026-01-07T09:00:00+00:00"),
        _row(10, MEETING_A, "2026-01-06T20:00:00+00:00"),
        _row(20, MEETING_A_PART2, "2026-01-06T21:00:00+00:00"),
    ]
    c = build_corpus(msgs)
    assert c.message_ids == (10, 20, 30), "хронологический порядок"
    assert c.source_text == MEETING_A + "\n\n" + MEETING_A_PART2 + "\n\n" + CHATTER
    assert "ахаха" in c.source_text, "случайная реплика не отброшена"


def test_q1_corpus_llm_text_has_boundaries_and_author_meta():
    """LLM-представление отделяет сообщения границами и метаданными автора."""
    c = build_corpus([_row(10, MEETING_A, "2026-01-06T20:00:00+00:00")])
    assert "════════ MESSAGE 10 ════════" in c.llm_text
    assert "Автор: U5001" in c.llm_text
    assert MEETING_A in c.llm_text
    # обёртка снимается без изменения текста сообщения
    assert strip_corpus_envelope(c.llm_text).strip() == MEETING_A.strip()
    assert "MESSAGE 10" not in strip_corpus_envelope(c.llm_text)


def test_q1_corpus_skips_bots_and_empty_text():
    """Сообщения бота и пустые сообщения в корпус не попадают."""
    c = build_corpus([_row(10, "", None), _row(11, "текст бота", None, bot=True), _row(12, "ок")])
    assert c.message_ids == (12,)


def test_q1_strip_envelope_keeps_author_line_inside_message_text():
    """«Автор: …» внутри текста человека не является метаданными корпуса."""
    raw = "Автор: Иван\nэто часть сообщения"
    assert strip_corpus_envelope(raw) == raw


def test_q1_corpus_snapshot_serializable():
    """Снимок корпуса содержит исходный текст и метаданные всех сообщений."""
    c = build_corpus([_row(10, MEETING_A, "2026-01-06T20:00:00+00:00")])
    snap = c.to_snapshot()
    assert snap["source_text"] == c.source_text
    assert snap["message_ids"] == [10]
    assert snap["messages"][0]["message_id"] == 10
    assert snap["messages"][0]["user_id"] == 5001


# ==== Q2: окно вт 22:00 — ср 06:00 и напоминание ====


def test_q2_heading_detection_requires_word_and_date():
    """Шапкой считается «собрание/протокол» + дата; короткая реплика — нет."""
    assert starts_with_protocol_heading(MEETING_A)
    assert starts_with_protocol_heading("ПРОТОКОЛ 02.09.2026\n\n1. Пункт.")
    assert not starts_with_protocol_heading("Протокол собрания 6 января")
    assert not starts_with_protocol_heading(CHATTER)
    assert not starts_with_protocol_heading("")


def test_q2_presence_window_boundaries():
    """В окно [вт 22:00, ср 06:00) попадает только сообщение в этих границах."""
    bounds = compute_cycle(TUE_START, "Europe/Moscow")
    inside = [_row(10, MEETING_A, iso(TUE_START))]
    after = [_row(10, MEETING_A, iso(msk(2026, 1, 7, 6, 30)))]
    before = [_row(10, MEETING_A, iso(msk(2026, 1, 6, 21, 0)))]
    assert has_protocol_heading_in_window(inside, bounds.start, bounds.reminder_at) is True
    assert has_protocol_heading_in_window(after, bounds.start, bounds.reminder_at) is False
    assert has_protocol_heading_in_window(before, bounds.start, bounds.reminder_at) is False


def test_q2_presence_window_ignores_non_heading_messages():
    """Случайные реплики и «документы-ссылки» присутствие протокола не создают."""
    bounds = compute_cycle(TUE_START, "Europe/Moscow")
    msgs = [
        _row(10, CHATTER, iso(TUE_START)),
        _row(11, "https://docs.google.com/document/d/abc/edit", iso(TUE_START)),
    ]
    assert has_protocol_heading_in_window(msgs, bounds.start, bounds.reminder_at) is False


async def test_q2_reminder_suppressed_by_protocol_in_window(tmp_path):
    """Протокол (шапка с датой) в окне вт 22:00 — ср 06:00 подавляет напоминание."""
    app, repo, clock, api = make_app(tmp_path)
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())  # вт 22:00: сессия
    clock.advance(minutes=30)  # вт 22:30
    await send_group(app, MEETING_A, mid=101)

    clock.set(msk(2026, 1, 7, 6, 0))  # ср 06:00
    await app.handle_scheduled(clock.now())
    reminders = [
        c for c in api.messages(CHAT, "sendMessage") if "Пришлите протокол" in c.payload.get("text", "")
    ]
    assert reminders == [], "протокол был в окне — напоминание не нужно"
    assert repo.active_regular_session().reminder_sent is False


async def test_q2_reminder_once_when_no_protocol(tmp_path):
    """Без протокола напоминание уходит РОВНО один раз и идемпотентно."""
    app, repo, clock, api = make_app(tmp_path)
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=30)
    await send_group(app, CHATTER, mid=101)  # не протокол

    clock.set(msk(2026, 1, 7, 6, 0))
    await app.handle_scheduled(clock.now())
    reminders = [
        c for c in api.messages(CHAT, "sendMessage") if "Пришлите протокол" in c.payload.get("text", "")
    ]
    assert len(reminders) == 1
    sid = repo.active_regular_session().id
    assert repo.get_session(sid).reminder_sent is True
    clock.advance(minutes=5)
    await app.handle_scheduled(clock.now())
    assert len(reminders) == 1, "повторный тик не дублирует напоминание"
    assert len([o for o in repo.outbox_by_session(sid) if o["kind"] in ("notice", "reminder")]) == 1


async def test_q2_late_protocol_does_not_suppress_reminder(tmp_path):
    """Протокол, присланный ПОСЛЕ окна (ср 10:00), напоминание не подавляет.

    Подавление возможно только по сообщению в окне вт 22:00 — ср 06:00: к 06:00
    сообщения ещё не было, значит напоминание уходит.
    """
    app, repo, clock, api = make_app(tmp_path)
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())
    clock.set(msk(2026, 1, 7, 10, 0))
    await send_group(app, MEETING_A, mid=101)  # после окна
    await app.handle_scheduled(clock.now())  # тик в ср 10:00
    reminders = [
        c for c in api.messages(CHAT, "sendMessage") if "Пришлите протокол" in c.payload.get("text", "")
    ]
    assert len(reminders) == 1


# ==== Q3: один анализ на весь корпус ====


async def test_q3_no_llm_call_before_analysis_time(tmp_path):
    """До вт 12:00 LLM не вызывается: новые сообщения только сохраняются."""
    llm = SpyTextLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=30)
    await send_group(app, MEETING_A, mid=101)
    clock.set(msk(2026, 1, 13, 11, 59, 59))
    await app.handle_scheduled(clock.now())
    assert llm.calls == [], "немедленного анализа по сообщению нет"

    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    assert len(llm.calls) == 1, "ровно один вызов на недельный корпус"


async def test_q3_multipart_protocol_one_call_with_both_parts(tmp_path):
    """Многочастный протокол: ОДИН вызов, обе части дословно и по порядку."""
    llm = SpyTextLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=30)
    await send_group(app, MEETING_A, mid=101, uid=5001)
    clock.advance(seconds=10)
    await send_group(app, MEETING_A_PART2, mid=102, uid=5001)

    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_regular_session().id
    assert len(llm.calls) == 1
    text = llm.calls[0]
    assert text.index("СОБРАНИЕ 20.04.26") < text.index("Механизм залога"), "хронология"
    assert "1. Домофон" in text and "разобрать короб" in text
    assert repo.list_questions(sid), "вопросы созданы по корпусу"
    q_texts = [q.source_text for q in repo.list_questions(sid)]
    assert all(qt in corpus_of(repo, sid).source_text for qt in q_texts), "цитаты дословны"


async def test_q3_two_meetings_and_chatter_in_one_corpus(tmp_path):
    """Два собрания и реплика в одну неделю: всё в корпусе, один вызов LLM."""
    llm = SpyTextLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=30)
    await send_group(app, MEETING_A, mid=101)
    clock.advance(seconds=10)
    await send_group(app, CHATTER, mid=102, uid=5002)
    clock.advance(seconds=10)
    await send_group(app, MEETING_B, mid=103)

    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_regular_session().id
    assert len(llm.calls) == 1
    assert repo.list_chronological_messages(sid) and [
        m["message_id"] for m in repo.list_chronological_messages(sid)
    ] == [101, 102, 103]
    assert "СОБРАНИЕ 27.04.26" in llm.calls[0] and "ахаха" in llm.calls[0]


async def test_q3_new_message_after_analysis_does_not_rerun_llm(tmp_path):
    """Сообщение после анализа сохраняется, но LLM повторно не вызывается."""
    llm = SpyTextLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=30)
    await send_group(app, MEETING_A, mid=101)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    assert len(llm.calls) == 1
    clock.advance(minutes=5)
    await send_group(app, MEETING_B, mid=102)
    await app.handle_scheduled(clock.now())
    assert len(llm.calls) == 1, "анализ выполняется один раз на сессию"
    sid = repo.active_regular_session().id
    assert repo.get_session(sid).analysis_done is True


async def test_q3_duplicate_update_and_edit_do_not_duplicate_corpus(tmp_path):
    """Повтор update и правка сообщения не задваивают текст в корпусе."""
    llm = SpyTextLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=30)
    base = make_message(
        MEETING_A, user_id=5001, chat_id=CHAT, thread_id=THREAD, message_id=101
    )
    await app.handle_update(base)
    await app.handle_update(base)  # повторная доставка того же update
    edited = make_edited_message(base, MEETING_A + "\n4. Правка добавила пункт.\n")
    await app.handle_update(edited)

    sid = repo.active_regular_session().id
    rows = repo.list_chronological_messages(sid)
    assert [m["message_id"] for m in rows] == [101], "одна строка на (chat_id, message_id)"
    c = corpus_of(repo, sid)
    assert c.source_text.count("СОБРАНИЕ 20.04.26") == 1
    assert "Правка добавила пункт" in c.source_text, "правка обновила текст"

    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    assert len(llm.calls) == 1
    assert llm.calls[0].count("Правка добавила пункт") == 1


async def test_q3_restart_no_second_analysis_no_duplicates(tmp_path):
    """Перезапуск посреди недели не запускает второй анализ и не дублирует вопросы."""
    db = str(tmp_path / "q.db")
    llm = SpyTextLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=30)
    await send_group(app, MEETING_A, mid=101)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_regular_session().id
    assert len(llm.calls) == 1
    q_before = len(repo.list_questions(sid))

    # «рестарт»: новое приложение (и репо) на той же базе
    app2, repo2, clock2, api2 = make_app(tmp_path, llm=llm, db_path=db)
    clock2.set(TUE_ANALYSIS)
    await app2.handle_scheduled(clock2.now())
    assert len(llm.calls) == 1, "повторного анализа после рестарта нет"
    assert len(repo2.list_questions(sid)) == q_before, "вопросы не задвоены"
    assert repo2.get_session(sid).analysis_done is True


# ==== Q4: итоговый документ по всему корпусу ====

async def test_q4_late_edit_does_not_shift_question_anchors(tmp_path):
    """Правка старого сообщения ПОСЛЕ анализа не сдвигает якоря вопросов.

    Статусы вопросов привязаны к блокам проанализированного текста. Если бы
    правка пересобирала документ, нумерация блоков сдвинулась бы и статус
    приклеился бы к чужому пункту.
    """
    app, repo, clock, api = make_app(tmp_path)
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=30)
    await send_group(app, MEETING_A, mid=101)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_regular_session().id
    assert repo.list_questions(sid)

    # правка первого сообщения добавляет ещё один пункт В НАЧАЛЕ текста
    base = make_message(MEETING_A, user_id=5001, chat_id=CHAT, thread_id=THREAD, message_id=101)
    await app.handle_update(
        make_edited_message(base, "1. Нужно срочно купить соль — Ян купит сегодня.\n\n" + MEETING_A)
    )

    clock.set(TUE_DEADLINE)
    await app.handle_scheduled(clock.now())
    snap = repo.get_snapshot(sid)
    blocks = extract_blocks(snap["protocol_text"])
    for q in snap["questions"]:
        i = int((q["source_anchor"] or "block:0").split(":")[1])
        assert blocks[i].text.startswith(q["source_text"].splitlines()[0]), (
            f"якорь {q['source_anchor']} указывает на чужой блок"
        )


async def test_q4_late_message_appended_and_preserved(tmp_path):
    """Сообщение после анализа дописывается в конец: документ полон, якоря целы."""
    app, repo, clock, api = make_app(tmp_path)
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=30)
    await send_group(app, MEETING_A, mid=101)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_regular_session().id

    clock.advance(minutes=5)
    await send_group(app, MEETING_B, mid=102)  # после анализа

    clock.set(TUE_DEADLINE)
    await app.handle_scheduled(clock.now())
    snap = repo.get_snapshot(sid)
    assert snap["corpus"]["message_ids"] == [101, 102], "позднее сообщение не потеряно"
    assert "СОБРАНИЕ 27.04.26" in snap["protocol_text"]
    ok, problems = preserve_check(snap)
    assert ok, f"документ потерял текст: {problems}"


# ==== Q4b: клиент отдаёт всё, планировщик — единственная точка проверки цитат ====


def test_q4b_scheduler_verifier_rejects_envelope_lines():
    """Служебные строки корпуса НЕ являются исходным текстом и не становятся
    вопросами: это проверяет планировщик (analysis.verify_items) по чистому
    исходнику. Клиент же больше не отклоняет ответ целиком — он отдаёт items
    дальше, а верификатор изолирует неподтверждённые (ТЗ A6)."""
    from commune_secretary.analysis import verify_items
    from commune_secretary.llm.base import AnalysisItem, ClassificationResult
    from commune_secretary.quotecheck import index_from_text

    c = build_corpus([_row(10, "Нужно купить хлеб", "2026-01-06T20:00:00+00:00")])
    index = index_from_text(c.source_text)
    # служебная граница корпуса — не исходный текст
    with_envelope = ClassificationResult(
        items=[AnalysisItem(quote="════════ MESSAGE 10 ════════", category="task")]
    )
    out = verify_items(with_envelope, index)
    assert not out.verified and len(out.unverified) == 1
    assert "не найдена дословно" in out.unverified[0].reason
    # мета-строка «Автор: …» корпуса — тоже не исходный текст
    with_meta = ClassificationResult(
        items=[AnalysisItem(quote="Автор: U5001", category="task")]
    )
    out2 = verify_items(with_meta, index)
    assert not out2.verified and "не найдена дословно" in out2.unverified[0].reason
    # настоящая цитата принимается
    ok = ClassificationResult(
        items=[AnalysisItem(quote="Нужно купить хлеб", category="task")]
    )
    assert len(verify_items(ok, index).verified) == 1


# ==== Q4: итоговый документ по всему корпусу ====


async def test_q4_snapshot_and_document_use_whole_corpus(tmp_path):
    """Снимок фиксирует весь корпус; документ сохраняет все строки без потерь."""
    app, repo, clock, api = make_app(tmp_path)
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=30)
    await send_group(app, MEETING_A, mid=101)
    clock.advance(seconds=10)
    await send_group(app, MEETING_A_PART2, mid=102)
    clock.set(msk(2026, 1, 7, 10, 0))
    await send_group(app, CHATTER, mid=103, uid=5002)

    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_regular_session().id
    clock.set(TUE_DEADLINE)
    await app.handle_scheduled(clock.now())

    assert repo.get_session(sid).state is SessionState.CLOSED
    snap = repo.get_snapshot(sid)
    expected = corpus_of(repo, sid).source_text
    assert snap["protocol_text"] == expected, "снимок = весь захваченный корпус"
    assert snap["corpus"]["message_ids"] == [101, 102, 103]
    ok, problems = preserve_check(snap)
    assert ok, f"документ потерял текст: {problems}"
    outbox = [
        o
        for o in repo.outbox_by_session(sid)
        if o["kind"] in ("final_protocol", "final_protocol_part")
    ]
    assert outbox, "финальный документ поставлен в очередь"
    payload = outbox[0]["payload"]
    # Сводка — самостоятельный отчёт; дословный корпус (оба протокола + реплика)
    # сохраняется отдельным приложением-исходником без потерь. Пустые строки —
    # разделители блоков, поэтому сверяются непустые строки (дословно, по порядку).
    src_lines = [ln.rstrip() for ln in payload["source_text"].splitlines() if ln.strip()]
    exp_lines = [ln.rstrip() for ln in expected.splitlines() if ln.strip()]
    assert src_lines == exp_lines, "исходник = весь захваченный корпус"
    assert "СОБРАНИЕ 20.04.26" in payload["source_text"]
    assert "ахаха" in payload["source_text"]
    text = payload["text"]
    assert "Актуализированный протокол" in text
    assert "ЗАДАЧИ" in text


# ==== Q5: варианты ответов модели (Claude Haiku 5.5) ====


def _client(resp_json: dict, model: str = "anthropic/claude-haiku-5.5"):
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=resp_json))
    )
    llm = OpenAICompatLLM("http://llm.test/v1", "k", model, timeout=5.0, http=http)
    return llm, http


def _choice(content, finish="stop", **message_extra) -> dict:
    message = {"content": content}
    message.update(message_extra)
    return {"choices": [{"message": message, "finish_reason": finish}]}


PROTO = "Нужно купить хлеб\n"


async def test_q5_missing_items_key_is_explicit_error():
    """Ответ без items (реальный дефект Haiku) — LLMError, а не пустой результат."""
    llm, http = _client(_choice(json.dumps({"warnings": []})))
    try:
        with pytest.raises(LLMError, match="items"):
            await llm.analyze_protocol(PROTO, [])
    finally:
        await http.aclose()


async def test_q5_literal_empty_object_is_explicit_error():
    """Литеральный «{}» от модели не подменяется на items=[]."""
    llm, http = _client(_choice("{}"))
    try:
        with pytest.raises(LLMError, match="пустой JSON"):
            await llm.analyze_protocol(PROTO, [])
    finally:
        await http.aclose()


async def test_q5_empty_content_is_explicit_error():
    """Пустой content (усечение/сбой провайдера) — LLMError с диагностикой."""
    llm, http = _client(_choice(""))
    try:
        with pytest.raises(LLMError, match="пустой content"):
            await llm.analyze_protocol(PROTO, [])
        assert "finish_reason=stop" in llm._last_diag
    finally:
        await http.aclose()


async def test_q5_reasoning_only_answer_diagnosed():
    """Ответ только с reasoning (content=None) — LLMError, длина reasoning видна."""
    llm, http = _client(_choice(None, reasoning_content="думаю над протоколом"))
    try:
        with pytest.raises(LLMError, match="пустой content"):
            await llm.analyze_protocol(PROTO, [])
        assert "reasoning_chars=20" in llm._last_diag
    finally:
        await http.aclose()


async def test_q5_truncated_answer_reports_finish_reason():
    """Обрыв по лимиту токенов: битый JSON + finish_reason в диагностике."""
    llm, http = _client(_choice('{"items": [{"quote": "Ну', finish="length"))
    try:
        with pytest.raises(LLMError, match="невалидный JSON"):
            await llm.analyze_protocol(PROTO, [])
        assert "finish_reason=length" in llm._last_diag
    finally:
        await http.aclose()


async def test_q5_malformed_json_is_error():
    llm, http = _client(_choice('{"items": [oops}'))
    try:
        with pytest.raises(LLMError, match="невалидный JSON"):
            await llm.analyze_protocol(PROTO, [])
    finally:
        await http.aclose()


async def test_q5_valid_structured_answer_accepted():
    """Валидный структурированный ответ принимается; model подставляется."""
    payload = {
        "items": [{"quote": "Нужно купить хлеб", "category": "task", "owner": None}]
    }
    llm, http = _client(_choice(json.dumps(payload)))
    try:
        res = await llm.analyze_protocol(PROTO, [])
        assert len(res.items) == 1 and res.items[0].quote == "Нужно купить хлеб"
        assert res.model == "anthropic/claude-haiku-5.5"
    finally:
        await http.aclose()


async def test_q5_content_as_parts_list_accepted():
    """content списком частей (structured parts) тоже разбирается."""
    payload = {"items": [{"quote": "Нужно купить хлеб", "category": "task"}]}
    llm, http = _client(_choice([{"type": "text", "text": json.dumps(payload)}]))
    try:
        res = await llm.analyze_protocol(PROTO, [])
        assert len(res.items) == 1
    finally:
        await http.aclose()


async def test_q5_http_error_and_non_json_reported():
    """HTTP 4xx/5xx и не-JSON тело — явная LLMError с кодом/размером."""
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(503, text="upstream down"))
    )
    llm = OpenAICompatLLM("http://llm.test/v1", "k", "anthropic/claude-haiku-5.5", http=http)
    try:
        with pytest.raises(LLMError, match="HTTP 503"):
            await llm.analyze_protocol(PROTO, [])
    finally:
        await http.aclose()

    http2 = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"<html>"))
    )
    llm2 = OpenAICompatLLM("http://llm.test/v1", "k", "anthropic/claude-haiku-5.5", http=http2)
    try:
        with pytest.raises(LLMError, match="не JSON"):
            await llm2.analyze_protocol(PROTO, [])
    finally:
        await http2.aclose()


async def test_q5_haiku_max_tokens_not_narrowing_reasoning():
    """Щедрый max_tokens по умолчанию: reasoning не отключается, обрезки нет."""
    llm, http = _client(_choice(json.dumps({"items": []})))
    try:
        assert llm.max_tokens == OpenAICompatLLM.DEFAULT_MAX_TOKENS
        assert llm.DEFAULT_MAX_TOKENS >= 8000
        assert llm._sampling_params() == {}, "для anthropic/* temperature не передаётся"
    finally:
        await http.aclose()


# ==== Q6: отказ анализа не рассылает опросы ====


async def test_q6_invalid_analysis_no_personal_polls(tmp_path):
    """Отказ LLM: ни вопросов, ни личных опросов, успех не зафиксирован."""
    llm = RealFailLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register(app, 5001, "Ян", "yan")
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=30)
    await send_group(app, MEETING_A, mid=101)

    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_regular_session().id
    session = repo.get_session(sid)
    assert session.analysis_done is False
    assert session.state is SessionState.AWAITING_PROTOCOL
    assert session.llm_mode == "analysis_failed"
    assert repo.list_questions(sid) == []
    assert repo.list_poll_delivery(sid) == []
    dms = [c for c in api.calls if c.method == "sendMessage" and c.payload.get("chat_id") == 5002]
    assert dms == [], "личных опросов при отказе анализа нет"
    assert "analysis_failed" in [e["kind"] for e in repo.last_log(30)]


# ==== Q7: изоляция тестового режима ====


async def test_q7_test_mode_corpus_isolated_from_weekly(tmp_path):
    """Корпус тестового топика не смешивается с недельным корпусом и наоборот."""
    llm = SpyTextLLM()
    app, repo, clock, api = make_tapp(tmp_path, llm=llm)
    register(app, 5001, "Ян", "yan")
    await app.handle_scheduled(clock.now())  # обычная сессия

    await send_group(app, MEETING_A, mid=101)  # недельный топик
    await app.handle_update(
        make_message(
            MEETING_B, user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=TEST_THREAD, message_id=300
        )
    )
    regular = repo.active_regular_session()
    test_sid = repo.test_session().id
    assert [m["message_id"] for m in repo.list_chronological_messages(regular.id)] == [101]
    assert [m["message_id"] for m in repo.list_chronological_messages(test_sid)] == [300]

    await app.handle_update(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await app.drain()
    assert len(llm.calls) == 1
    assert "СОБРАНИЕ 27.04.26" in llm.calls[0]
    assert "СОБРАНИЕ 20.04.26" not in llm.calls[0], "недельный корпус не попал в тест-анализ"
    assert repo.get_session(regular.id).analysis_done is False
    assert repo.list_questions(test_sid)


# ==== Q8: ответственный не «прилипает» к случайному участнику ====


def test_q8_roma_does_not_match_gosha():
    """«Рома» НЕ сопоставляется с «Гоша» (lev=2 на коротких именах): None."""
    gosha = mk_member(249601025, "Mush", "mush")
    gosha.name_variants = ["Mush", "Гоша"]
    assert match_name("Рома", [gosha]) is None
    assert match_name("Саша", [gosha]) is None


def test_q8_single_typo_still_matches():
    """Опечатка в 1 символ по-прежнему распознаётся (политика не сломана)."""
    gosha = mk_member(249601025, "Mush", "mush")
    gosha.name_variants = ["Mush", "Гоша"]
    assert match_name("Гошка", [gosha]).tg_user_id == 249601025
    ivan = mk_member(1, "Иван", "ivan")
    assert match_name("Иввн", [ivan]).tg_user_id == 1


# ==== Q9: «Назад» на экране «Моё имя» ====


async def test_q9_name_back_goes_to_main(tmp_path):
    """Кнопка «Назад» на UI-10 ведёт на главную (был self-loop nme -> nme)."""
    from commune_secretary.ui.controller import UIController

    api = FakeApi()
    repo = Repo(connect(str(tmp_path / "q9.db")))
    clock = FakeClock(TUE_ANALYSIS)
    repo.upsert_member(mk_member(5301, "Ян", "yan"), datetime.now(tz=UTC))
    ctrl = UIController(repo, clock, MockLLM(), api, group_chat_id=CHAT, admin_id=None)
    mid = (await api.send_message(9301, "основной экран"))["message_id"]
    res = await ctrl.handle_callback(5301, 9301, mid, "nme")
    assert "Основное имя" in res.screen.text
    back = [b.data for row in res.screen.keyboard for b in row]
    assert "mn" in back and "nme" not in back, "«Назад» ведёт на главную, не на себя"
    res_main = await ctrl.handle_callback(5301, 9301, mid, "mn")
    assert "Секретарь коммуны" in res_main.screen.text


async def test_q9_name_back_before_and_after_analysis(tmp_path):
    """Переход доступен и до, и после тестового анализа (сессия может быть любой)."""
    from commune_secretary.ui.controller import UIController

    repo = Repo(connect(str(tmp_path / "q9b.db")))
    clock = FakeClock(TUE_ANALYSIS)
    api = FakeApi()
    repo.upsert_member(mk_member(5301, "Ян", "yan"), datetime.now(tz=UTC))
    ctrl = UIController(repo, clock, MockLLM(), api, group_chat_id=CHAT, admin_id=None)
    mid = (await api.send_message(9301, "x"))["message_id"]
    for _ in range(2):
        res = await ctrl.handle_callback(5301, 9301, mid, "nme")
        assert "mn" in [b.data for row in res.screen.keyboard for b in row]
        res2 = await ctrl.handle_callback(5301, 9301, mid, "mn")
        assert "Секретарь коммуны" in res2.screen.text
