"""Группа Q: регрессии трёх живых дефектов GorSec.

Q1  Многочастный протокол: Telegram режет текст на сообщения ≤4096 символов;
    части одного собрания должны склеиваться хронологически ДО вызова LLM и
    уходить в анализ ОДНИМ запросом (раньше анализировалась только последняя
    часть — терялась первая половина протокола).
Q2  Ответственный: имя, не сопоставимое с зарегистрированными участниками,
    не должно «прилипать» к случайному человеку (реальный дефект «Рома» ->
    «Гоша» на Левенштейне 2) и не переадресовываться на инициатора теста.
Q3  Кнопка «Назад» на экране «Моё имя» возвращает на главную (был self-loop).

Без сети: FakeApi + FakeClock + MockLLM.
"""

from __future__ import annotations

from datetime import UTC, datetime

from commune_secretary.app import App
from commune_secretary.clock import FakeClock, msk
from commune_secretary.config import Settings
from commune_secretary.ingest import (
    PART_SEPARATOR,
    candidate_text,
    group_protocol_documents,
    select_protocol,
    select_supplements,
)
from commune_secretary.llm.mock import MockLLM
from commune_secretary.matcher import match_name
from commune_secretary.storage import Repo, connect
from tests.fake_env import (
    FakeApi,
    make_message,
    mk_member,
)

CHAT = -1002000
THREAD = 55
TEST_CHAT = -1009999
TEST_THREAD = 77
INITIATOR = 999

# Часть 1 и часть 2 одного собрания: вторая продолжает первую БЕЗ шапки.
# Объём и число маркеров — как у реального текста (score >= 0.5 у каждой части).
PART1 = """СОБРАНИЕ 20.04.26

Присутствовали: Ян, Влад, Яся, Марк, Рома
Секретарь: Ян

1. Домофон. Влад купил защёлку, установить планирует в воскресенье; нужен новый
уплотнитель и, возможно, доводчик. Стоит сейчас около 60к, и надо понять,
берём ли мы это в общий бюджет или скидываемся отдельно.

2. Кухня. Кран капает уже две недели, Марк обещал поменять прокладку в выходные.

3. Светильник в коридоре мигает, кто-нибудь посмотрит проводку до пятницы.

4. Холодильник в общей комнате шумит по ночам, надо решить, чиним или меняем.

5. Коврик в прихожую совсем стёрся, нужно купить новый и недорого.
"""

PART2 = """Механизм залога предлагаю такой: стоимость комбика покрывает три месяца
жизни в коммуне, а дальше он переходит во владение коммуны окончательно.
Об этом стоит спросить у секретаря — в прошлый протокол вносили похожий пункт,
но решение отложили. Кроме того, надо навести порядок с дежурствами: график
на месяц согласует Влад и пришлёт его в чат до конца недели, а анонс мероприятия
подготовит Яся. Также нужно разобрать короб в кладовке, там много барахла.
"""

# Мини-протокол для тестового режима: шапка + задача с зарегистрированным
# исполнителем + 3 пункта и шапка (score_protocol >= 0.5 у сообщения).
TEST_PROTOCOL = """Протокол собрания 13 января

Присутствовали: Влад, Яся, Марк
Секретарь: Марк

1. Влад обещал починить домофон в подъезде и пришлёт фото готовой работы.

2. Яся должна согласовать расписание дежурств на месяц
   и пришлёт его в чат до конца недели.

3. Марк подготовит список покупок для кухни к пятнице.
"""


def make_app(tmp_path, now=None, llm=None, **extra) -> tuple[App, Repo, FakeClock, FakeApi]:
    clock = FakeClock(now or msk(2026, 1, 6, 22, 0, 5))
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
        now=msk(2026, 1, 13, 12, 0, 5),
        test_chat_id=TEST_CHAT,
        test_thread_id=TEST_THREAD,
        test_initiator_id=INITIATOR,
        **extra,
    )


def register(app: App, uid: int, name: str, uname: str | None = None) -> None:
    app.repo.upsert_member(mk_member(uid, name, uname), datetime.now(tz=UTC))


async def send_group(app: App, text: str, mid: int, uid: int = 5001) -> None:
    await app.handle_update(make_message(text, user_id=uid, chat_id=CHAT, thread_id=THREAD, message_id=mid))


class SpyTextLLM(MockLLM):
    """MockLLM, запоминающий текст каждого вызова analyze_protocol."""

    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []

    async def analyze_protocol(self, text, refs):
        self.texts.append(text)
        return await super().analyze_protocol(text, refs)


def _msg_row(mid: int, text: str, score: float, *, uid: int = 5001, chat: int = CHAT,
             thread: int = THREAD, edit: str | None = None) -> dict:
    """Строка protocol_messages, как её отдаёт Repo.list_protocol_messages."""
    return {
        "message_id": mid,
        "chat_id": chat,
        "thread_id": thread,
        "candidate_score": score,
        "edit_date": edit,
        "payload": {"text": text, "user_id": uid, "is_bot": False, "thread_id": thread},
    }


# ==== Q1: склейка частей протокола ====


def test_q1_two_parts_grouped_and_concatenated():
    """Две части одного собрания -> один документ, текст = часть1 + разделитель + часть2."""
    msgs = [_msg_row(76, PART1, 0.52), _msg_row(77, PART2, 0.52)]
    docs = group_protocol_documents(msgs)
    assert [[m["message_id"] for m in d] for d in docs] == [[76, 77]]

    cand = select_protocol(msgs)
    assert cand["message_id"] == 77, "основное (последнее) сообщение документа"
    assert cand["part_ids"] == (76, 77)
    text = candidate_text(cand)
    # ни один символ частей не потерян, порядок хронологический
    assert text == PART1 + PART_SEPARATOR + PART2
    assert "около 60к," in text and "Механизм залога" in text


def test_q1_new_header_starts_new_document():
    """Сообщение с новой шапкой («СОБРАНИЕ …») — НЕ продолжение, а другой документ."""
    other = "СОБРАНИЕ 27.04.26\n\n1. Новая повестка: купить лампы.\n"
    msgs = [_msg_row(76, PART1, 0.52), _msg_row(77, PART2, 0.52), _msg_row(80, other, 0.6)]
    docs = group_protocol_documents(msgs)
    assert [[m["message_id"] for m in d] for d in docs] == [[76, 77], [80]]
    # выбран свежий документ (шапка нового собрания), не склейка
    assert select_protocol(msgs)["message_id"] == 80


def test_q1_unrelated_and_low_score_not_glued():
    """Случайная короткая реплика (score < 0.5) и weblink-заголовок протокол не удлиняют."""
    chatty = _msg_row(78, "ахаха, ну вы даёте", 0.2)
    link = _msg_row(79, "https://docs.google.com/document/d/abc/edit", 0.3)
    msgs = [_msg_row(76, PART1, 0.52), _msg_row(77, PART2, 0.52), chatty, link]
    cand = select_protocol(msgs)
    assert cand["part_ids"] == (76, 77), "в документ входят только протоколоподобные части"
    assert "ахаха" not in candidate_text(cand)


def test_q1_single_message_and_other_sender_not_glued():
    """Сообщение ДРУГОГО отправителя не приклеивается к части документа."""
    foreign = _msg_row(78, "Ответ на прошлое сообщение продолжается тут", 0.6, uid=5002)
    msgs = [_msg_row(76, PART1, 0.52), foreign]
    docs = group_protocol_documents(msgs)
    assert [[m["message_id"] for m in d] for d in docs] == [[76], [78]], "разные отправители"
    cand = select_protocol(msgs, fixed_message_id=76)
    assert cand["part_ids"] == (76,)
    assert "Ответ на прошлое" not in candidate_text(cand)


def test_q1_single_message_protocol_unchanged():
    """Одиночное сообщение-протокол: документ из одной части, текст дословно."""
    msgs = [_msg_row(60, PART1, 0.83)]
    cand = select_protocol(msgs)
    assert cand["message_id"] == 60 and cand["part_ids"] == (60,)
    assert candidate_text(cand) == PART1


async def test_q1_duplicate_update_does_not_duplicate_part(tmp_path):
    """Повторная доставка update (дубликат/правка) не задваивает текст части."""
    llm = SpyTextLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=5)
    await send_group(app, PART1, mid=76)
    clock.advance(seconds=5)
    await send_group(app, PART2, mid=77)
    clock.advance(seconds=5)
    await send_group(app, PART2, mid=77)  # тот же update доставлен повторно

    msgs = repo.list_protocol_messages(repo.active_regular_session().id)
    assert [m["message_id"] for m in msgs].count(77) == 1, "одна строка на message_id"

    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    assert len(llm.texts) == 1, "один вызов LLM даже при повторе update"
    assert llm.texts[0].count("Механизм залога") == 1
    assert [m["message_id"] for m in repo.list_protocol_messages(repo.active_regular_session().id)] == [76, 77]


def test_q1_edit_later_part_keeps_chronology():
    """Правка второй части (edit_date) не меняет порядок частей — он по message_id."""
    msgs = [
        _msg_row(76, PART1, 0.52),
        _msg_row(77, PART2 + "3. Правка добавила пункт.\n", 0.6, edit="2026-01-06T23:55:00+00:00"),
    ]
    cand = select_protocol(msgs)
    assert cand["part_ids"] == (76, 77)
    assert candidate_text(cand).endswith("3. Правка добавила пункт.\n")


def test_q1_fixed_main_truncates_later_parts():
    """После фиксации основного сообщения (после анализа) поздние части не дописываются."""
    msgs = [_msg_row(76, PART1, 0.52), _msg_row(77, PART2, 0.52)]
    cand = select_protocol(msgs, fixed_message_id=76)
    assert cand["part_ids"] == (76,), "текст обрезан до зафиксированной части"
    assert candidate_text(cand) == PART1


# ==== Q1: полный цикл через App — LLM получает ОБЕ части одним вызовом ====


async def test_q1_full_cycle_llm_receives_both_parts(tmp_path):
    """Две части протокола -> один вызов LLM с полным текстом; снимок содержит обе части."""
    from commune_secretary.clock import compute_cycle

    llm = SpyTextLLM()
    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())  # старт сессии вт 22:00
    clock.advance(minutes=30)
    await send_group(app, PART1, mid=76, uid=5001)
    clock.advance(seconds=12)
    await send_group(app, PART2, mid=77, uid=5001)

    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    sid = repo.find_session_by_cycle(compute_cycle(clock.now()).start).id
    assert len(llm.texts) == 1, "ровно один вызов LLM на протокол"
    assert llm.texts[0] == PART1 + PART_SEPARATOR + PART2
    assert "около 60к," in llm.texts[0], "первая часть дошла до модели"

    clock.set(msk(2026, 1, 13, 21, 30, 0))
    await app.handle_scheduled(clock.now())
    snap = repo.get_snapshot(sid)
    assert snap["protocol_text"] == PART1 + PART_SEPARATOR + PART2
    assert snap["protocol_message_id"] == 77
    assert snap["supplements"] == [], "части документа не попадают в дополнения"


async def test_q1_supplements_only_after_whole_document(tmp_path):
    """Дополнение после документа включается; части документа — нет."""
    msgs = [_msg_row(76, PART1, 0.52), _msg_row(77, PART2, 0.52)]
    cand = select_protocol(msgs)
    supp = _msg_row(90, "Дополнение к протоколу: 3. Покрасить забор — Ян.", 0.3)
    out = select_supplements(msgs + [supp], cand)
    assert [s["message_id"] for s in out] == [90]


# ==== Q2: ответственный не «прилипает» к случайному участнику ====


def test_q2_roma_does_not_match_gosha():
    """«Рома» НЕ сопоставляется с «Гоша» (lev=2 на коротких именах): None."""
    gosha = mk_member(249601025, "Mush", "mush")
    gosha.name_variants = ["Mush", "Гоша"]
    assert match_name("Рома", [gosha]) is None
    assert match_name("Саша", [gosha]) is None


def test_q2_single_typo_still_matches():
    """Опечатка в 1 символ по-прежнему распознаётся (политика не сломана)."""
    gosha = mk_member(249601025, "Mush", "mush")
    gosha.name_variants = ["Mush", "Гоша"]
    assert match_name("Гошка", [gosha]).tg_user_id == 249601025
    ivan = mk_member(1, "Иван", "ivan")
    assert match_name("Иввн", [ivan]).tg_user_id == 1


async def test_q2_foreign_task_not_reassigned_in_test(tmp_path):
    """Задача чужого человека в тестовой сессии не уходит инициатору."""
    app, repo, clock, api = make_tapp(tmp_path, test_only=True)
    register(app, 5002, "Влад", "vlad")
    # протокол: задача Владу (зарегистрирован). В test_only личный опрос уходит
    # ТОЛЬКО инициатору; задача при этом остаётся за Владом.
    await app.handle_update(
        make_message(
            TEST_PROTOCOL,
            user_id=INITIATOR,
            chat_id=TEST_CHAT,
            thread_id=TEST_THREAD,
            message_id=300,
        )
    )
    await app.handle_update(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await app.drain()
    sid = repo.test_session().id
    q = next(q for q in repo.list_questions(sid) if q.assignee_id == 5002)
    assert q.assignee_id == 5002, "задача осталась за своим исполнителем, не переадресована"
    delivered = [
        c for c in api.calls if c.method == "sendMessage" and c.payload.get("chat_id") == 5002
    ]
    assert delivered == [], "реальному участнику опрос в test_only не отправляется"
    assert any(e["kind"] == "test_dm_skipped" for e in repo.last_log(50)), (
        "пропуск доставки зажурналирован"
    )


async def test_q2_test_dm_all_explicit_authorization(tmp_path):
    """Явное SECRETARY_TEST_DM_ALL разрешает тестовую рассылку всем участникам."""
    app, repo, clock, api = make_tapp(tmp_path, test_only=True, test_dm_all_members=True)
    register(app, 5002, "Влад", "vlad")
    await app.handle_update(
        make_message(
            TEST_PROTOCOL,
            user_id=INITIATOR,
            chat_id=TEST_CHAT,
            thread_id=TEST_THREAD,
            message_id=300,
        )
    )
    await app.handle_update(
        make_message(
            "/test_start", user_id=INITIATOR, chat_id=TEST_CHAT, thread_id=None, message_id=901
        )
    )
    await app.drain()
    delivered = [
        c for c in api.calls if c.method == "sendMessage" and c.payload.get("chat_id") == 5002
    ]
    assert delivered, "при явном разрешении опрос уходит реальному участнику"


# ==== Q3: «Назад» на экране «Моё имя» ====


async def test_q3_name_back_goes_to_main(tmp_path):
    """Кнопка «Назад» на UI-10 ведёт на главную (был self-loop nme -> nme)."""
    from commune_secretary.ui.controller import UIController

    api = FakeApi()
    repo = Repo(connect(str(tmp_path / "q3.db")))
    clock = FakeClock(msk(2026, 1, 13, 12, 0, 5))
    repo.upsert_member(mk_member(5301, "Ян", "yan"), datetime.now(tz=UTC))
    ctrl = UIController(repo, clock, MockLLM(), api, group_chat_id=CHAT, admin_id=None)
    mid = (await api.send_message(9301, "основной экран"))["message_id"]
    res = await ctrl.handle_callback(5301, 9301, mid, "nme")
    assert "Основное имя" in res.screen.text
    back = [b.data for row in res.screen.keyboard for b in row]
    assert "mn" in back and "nme" not in back, "«Назад» ведёт на главную, не на себя"
    res_main = await ctrl.handle_callback(5301, 9301, mid, "mn")
    assert "Секретарь коммуны" in res_main.screen.text


async def test_q3_name_back_before_and_after_analysis(tmp_path):
    """Переход доступен и до, и после тестового анализа (сессия может быть любой)."""
    from commune_secretary.ui.controller import UIController

    repo = Repo(connect(str(tmp_path / "q3b.db")))
    clock = FakeClock(msk(2026, 1, 13, 12, 0, 5))
    api = FakeApi()
    repo.upsert_member(mk_member(5301, "Ян", "yan"), datetime.now(tz=UTC))
    ctrl = UIController(repo, clock, MockLLM(), api, group_chat_id=CHAT, admin_id=None)
    mid = (await api.send_message(9301, "x"))["message_id"]
    for _ in range(2):
        res = await ctrl.handle_callback(5301, 9301, mid, "nme")
        assert "mn" in [b.data for row in res.screen.keyboard for b in row]
        res2 = await ctrl.handle_callback(5301, 9301, mid, "mn")
        assert "Секретарь коммуны" in res2.screen.text


# ==== Q4: аудит связки «текст протокола -> исполнитель» в журнале ====


async def test_q4_analysis_protocol_log_has_parts(tmp_path):
    """analysis_protocol журналирует части протокола и число символов."""
    app, repo, clock, api = make_app(tmp_path)
    register(app, 5002, "Влад", "vlad")
    await app.handle_scheduled(clock.now())
    clock.advance(minutes=5)
    await send_group(app, PART1, mid=76)
    clock.advance(seconds=5)
    await send_group(app, PART2, mid=77)
    clock.set(msk(2026, 1, 13, 12, 0, 5))
    await app.handle_scheduled(clock.now())
    entries = [e for e in repo.last_log(50) if e["kind"] == "analysis_protocol"]
    assert entries, "запись аудита есть"
    detail = entries[-1]["detail"]
    assert "protocol_message_id=77" in detail
    assert "parts=[76, 77]" in detail
    assert "chars=" in detail, "число символов протокола в аудите"
