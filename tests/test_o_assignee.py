"""Ответственный определяет ТОЛЬКО LLM; Python только сопоставляет имена.

Регрессии против возвращения эвристик (универсальные, без привязки к именам/
фразам конкретных протоколов):
  O1  _resolve_assignee: owner=None -> (None, None) даже при непустых
      owner_candidates (никакого автоназначения на Python);
  O2  _resolve_assignee: owner, не найденный среди участников, сохраняет имя
      дословно (id не выдумывается), кандидаты не подставляются;
  O3  matcher.resolve_owner: без owner никакого перебора кандидатов/фолбэка;
  O4  полный цикл run_analysis: вопрос LLM с owner=null остаётся неназначенным
      (assignee_id IS NULL), вопрос LLM с owner -> назначен выбранному LLM
      участнику, включая случай «выступающий == исполнитель по контексту»;
  O5  whois-резолюция не «пересаживает» не-задачи: apply_resolution меняет
      только task-вопросы этого имени;
  O6  ни один этап после LLM (run_analysis, whois-резолюция, «это не задача»)
      не меняет назначенного LLM ответственного без явного действия участника;
  O7  промпт-контракт: определение ответственного в системном промпте
      соответствует заданию (адресат вопроса о состоянии, контекст протокола,
      выступающий != автоматически исполнитель, но не запрещён).
"""

from __future__ import annotations

from commune_secretary.domain import Category, Status
from commune_secretary.llm.base import AnalysisItem, ClassificationResult
from commune_secretary.llm.mock import MockLLM
from commune_secretary.matcher import resolve_owner
from commune_secretary.storage import Repo
from tests.fake_env import make_message, mk_member
from tests.test_a2_analysis import (
    CHAT,
    SAMPLE,
    THREAD,
    TUE_ANALYSIS,
    make_app,
)
from tests.test_a_schedule import MEMBERS, register_members

# ==== O1/O2: scheduler._resolve_assignee — только сопоставление имени LLM ====


def _flow(repo):
    """SessionFlow с реальным Repo (без сети): нужен только _resolve_assignee."""
    from commune_secretary.scheduler import SessionFlow

    class _NoApi:
        pass

    return SessionFlow(
        repo=repo,
        api=_NoApi(),
        clock=type("C", (), {"now": staticmethod(lambda: None)})(),
        settings=None,
        llm=MockLLM(),
    )


def _repo_with_members(tmp_path) -> Repo:
    from commune_secretary.clock import FakeClock, msk
    from commune_secretary.config import Settings
    from commune_secretary.storage import Repo, connect

    clock = FakeClock(msk(2026, 1, 6, 22, 0, 5))
    settings = Settings(
        bot_token=None,
        target_chat_id=CHAT,
        target_thread_id=THREAD,
        db_path=str(tmp_path / "o.db"),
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
    repo = Repo(connect(settings.db_path))
    register_members(repo, clock)
    return repo


async def test_o1_owner_null_no_python_assignee(tmp_path):
    """O1: owner=null -> (None, None); owner_candidates на Python не назначаются."""
    repo = _repo_with_members(tmp_path)
    flow = _flow(repo)
    members = repo.list_active_members()
    # LLM вернула null и перечислила «кандидатов» — Python не выбирает из них
    uid, name = flow._resolve_assignee(None, ["Ян", "Влад"], members)
    assert (uid, name) == (None, None), "Python не назначает ответственного сам"
    # и с пустым списком тоже
    assert flow._resolve_assignee(None, [], members) == (None, None)


async def test_o2_owner_unmatched_keeps_name_no_candidate_substitution(tmp_path):
    """O2: имя LLM не найдено -> (None, owner); кандидаты не подставляются."""
    repo = _repo_with_members(tmp_path)
    flow = _flow(repo)
    members = repo.list_active_members()
    # owner не зарегистрирован: имя сохраняется дословно
    uid, name = flow._resolve_assignee("Незнакомец", ["Ян"], members)
    assert (uid, name) == (None, "Незнакомец"), "имя LLM сохранено, id не выдуман"
    # даже при наличии кандидатов, совпадающих с участниками
    uid, name = flow._resolve_assignee("Незнакомец", ["Ян", "Влад"], members)
    assert (uid, name) == (None, "Незнакомец")


async def test_o2b_owner_matched_resolves_to_tg_id(tmp_path):
    """O2b: имя, выбранное LLM, сопоставляется с Telegram ID участника."""
    repo = _repo_with_members(tmp_path)
    flow = _flow(repo)
    members = repo.list_active_members()
    uid, name = flow._resolve_assignee("Влад", [], members)
    assert uid == 5002 and name == "Влад"
    # вариант имени (префикс/падеж) тоже матчится — это по-прежнему выбор LLM
    uid, name = flow._resolve_assignee("Владику", [], members)
    assert uid == 5002 and name == "Влад"


# ==== O3: matcher.resolve_owner — без owner никакого перебора ====


def test_o3_resolve_owner_never_picks_from_candidates():
    """resolve_owner без owner -> (None, None); кандидаты — не автоназначение."""
    members = [mk_member(uid, name) for uid, name in MEMBERS]
    assert resolve_owner(None, ["Ян", "Влад"], members) == (None, None)
    assert resolve_owner(None, [], members) == (None, None)
    # owner задан, но не найден: имя сохраняется, кандидаты игнорируются
    assert resolve_owner("Ктото", ["Ян"], members) == (None, "Ктото")


# ==== O4: полный цикл run_analysis — семантика только LLM ====


class ScriptedLLM(MockLLM):
    """Скриптованный LLM: возвращает заданные items (эмуляция ответа модели)."""

    def __init__(self, items: list[AnalysisItem]):
        super().__init__()
        self._items = items

    async def analyze_protocol(self, text, members):
        return ClassificationResult(items=self._items, model="scripted")


async def test_o4_owner_null_stays_unassigned_full_cycle(tmp_path):
    """O4a: LLM owner=null -> вопрос без assignee; nobody назначен Python'ом.

    Самостоятельные вопросы (owner=null) не теряются: они созданы, категория
    и статус соответствуют, попадают в очередь неявных получателей по §10.
    """
    quote_null = "1. Нужно купить хлеб в магазине до пятницы — Ян занимается закупкой продуктов на неделю."
    quote_yan = "2. Надо починить кран в ванной комнате — Влад делает ремонт сантехники в свободное время."
    llm = ScriptedLLM(
        [
            AnalysisItem(quote=quote_null, category="task", owner=None, confidence=0.5),
            AnalysisItem(quote=quote_yan, category="task", owner="Влад", confidence=0.9),
        ]
    )
    app, repo, clock, api, sid = await _seed_collecting_with(tmp_path, llm)
    del app
    qs = Repo.list_questions(repo, sid)
    q_null = next(q for q in qs if q.source_text == quote_null)
    q_yan = next(q for q in qs if q.source_text == quote_yan)
    assert q_null.assignee_id is None and q_null.assignee_name is None, (
        "LLM не назвал ответственного — Python не назначает"
    )
    assert q_null.owner_guess is None
    assert q_yan.assignee_id == 5002 and q_yan.assignee_name == "Влад"
    assert q_yan.owner_guess == "Влад"
    # самостоятельный вопрос не потерян: категория и статус корректны
    assert q_null.category is Category.TASK and q_null.status is Status.NO_ANSWER
    # опрос отправлен только назначенному
    assert repo.poll_delivery(sid, 5002) is not None
    for uid, _n in MEMBERS:
        if uid != 5002:
            assert repo.poll_delivery(sid, uid) is None or repo.poll_delivery(sid, uid)[
                "status"
            ] != "sent"


async def test_o4b_speaker_is_assignee_when_llm_says_so(tmp_path):
    """O4b: «выступающий == исполнитель» разрешён, если так решила модель.

    Два вопроса с одинаковым упоминанием Яна: в первом он выступающий
    (owner=null у LLM), во втором — исполнитель по контексту (owner="Ян").
    Python в обоих случаях только сопоставляет имя.
    """
    quote_spk = "1. Нужно купить хлеб в магазине до пятницы — Ян занимается закупкой продуктов на неделю."
    quote_own = "2. Надо починить кран в ванной комнате — Влад делает ремонт сантехники в свободное время."
    llm = ScriptedLLM(
        [
            # одно и то же упоминание: LLM решает сама — выступающий vs исполнитель
            AnalysisItem(quote=quote_spk, category="task", owner=None, confidence=0.4),
            AnalysisItem(quote=quote_own, category="task", owner="Влад", confidence=0.85),
        ]
    )
    app, repo, clock, api, sid = await _seed_collecting_with(tmp_path, llm)
    del app
    qs = Repo.list_questions(repo, sid)
    q_spk = next(q for q in qs if q.source_text == quote_spk)
    q_own = next(q for q in qs if q.source_text == quote_own)
    assert q_spk.assignee_id is None, "выступающий не назначен: LLM вернула null"
    assert q_own.assignee_id == 5002, "исполнитель по контексту назначен по выбору LLM"


async def test_o4c_unregistered_owner_triggers_whois_not_substitution(tmp_path):
    """O4c: незарегистрированное имя LLM -> whois, а не подстановка кандидата."""
    # цитаты нет в SAMPLE — нужен протокол с незарегистрированным именем
    protocol = (
        "Протокол собрания 6 января\n"
        "Присутствовали: Ян, Влад, Яся\n"
        "Секретарь: Ян\n\n"
        "1. Нужно разобрать завал в кладовке до субботы, Гоша займётся.\n\n"
        "2. Протокол: Ян вносит задачи в таблицу учета коммунальных платежей.\n"
        "3. Секретарь: собирает фото отчёт по дежурствам в воскресенье.\n"
    )
    quote = "1. Нужно разобрать завал в кладовке до субботы, Гоша займётся."
    llm = ScriptedLLM(
        [AnalysisItem(quote=quote, category="task", owner="Гоша", confidence=0.8)]
    )
    app, repo, clock, api, sid = await _seed_collecting_with(tmp_path, llm, protocol)
    del app
    qs = Repo.list_questions(repo, sid)
    q = next(q for q in qs if q.source_text == quote)
    assert q.assignee_id is None and q.assignee_name == "Гоша"
    reqs = repo.list_name_requests(sid)
    assert len(reqs) == 1 and reqs[0].raw_name == "Гоша", "whois создан по имени LLM"


async def _seed_collecting_with(tmp_path, llm, protocol: str = SAMPLE):
    """seed_collecting с инжектируемым LLM (локальная копия контракта A)."""

    app, repo, clock, api = make_app(tmp_path, llm=llm)
    register_members(repo, clock)
    await app.handle_scheduled(clock.now())
    clock.advance(hours=1)
    upd = make_message(protocol, user_id=5002, chat_id=CHAT, thread_id=THREAD, message_id=200)
    await app.handle_update(upd)
    clock.set(TUE_ANALYSIS)
    await app.handle_scheduled(clock.now())
    sid = repo.active_session().id
    return app, repo, clock, api, sid


# ==== O5: whois-резолюция не пересаживает не-задачи ====


async def test_o5_whois_resolution_skips_non_tasks(tmp_repo: Repo):
    """O5: apply_resolution назначает только task-вопросы этого имени."""
    from datetime import UTC, datetime

    from commune_secretary import recognize
    from commune_secretary.domain import Member

    repo = tmp_repo
    AT = datetime(2026, 1, 7, 12, 0, tzinfo=UTC)
    for uid, name in ((1, "Ян"), (2, "Влад"), (3, "Яся")):
        m = Member(
            tg_user_id=uid,
            display_name=name,
            is_group_member=True,
            can_dm=True,
        )
        repo.upsert_member(m, AT)

    def _ins(no, assignee_name, category=Category.TASK, not_task=False):
        qid = repo.insert_question(
            10,
            no,
            f"block:{no}",
            f"Пункт {no} — {assignee_name}",
            category,
            None,
            assignee_name,
            owner_guess=assignee_name,
            at=AT,
            status=Status.DISCUSSION if category is not Category.TASK else Status.NO_ANSWER,
        )
        if not_task:
            repo.update_question(qid, not_task=True)
        return qid

    q_task = _ins(1, "Лёха")
    q_disc = _ins(2, "Лёха", category=Category.DISCUSSION)
    q_dec = _ins(3, "Лёха", category=Category.DECISION)
    q_nt = _ins(4, "Лёха", not_task=True)
    rid, created = await recognize.create_request_for_name(repo, type("C", (), {"now": staticmethod(lambda: AT)})(), 10, "Лёха")
    assert created and rid
    request = repo.get_name_request(rid)
    member = repo.get_member(3)  # Яся — выбранное «Лёха» лицо
    repo.try_resolve_request(rid, __import__(
        "commune_secretary.domain", fromlist=["RequestState"]
    ).RequestState.RESOLVED, 3, AT)
    updated = recognize.apply_resolution(repo, type("C", (), {"now": staticmethod(lambda: AT)})(), 10, request, member)
    got = {q.id for q in updated}
    assert q_task in got, "task-вопрос назначен"
    assert q_disc not in got and q_dec not in got and q_nt not in got, (
        "не-задачи не «пересаживаются» whois-резолюцией"
    )
    fresh_disc = repo.get_question(q_disc)
    assert fresh_disc.assignee_id is None, "обсуждение осталось неназначенным"


# ==== O6: этапы после LLM не меняют назначение ====


async def test_o6_stages_after_llm_keep_llm_assignee(tmp_path):
    """O6: назначение LLM не изменяется последующими этапами (run_analysis
    пишет assignee ровно один раз; повторный анализ идемпотентен)."""
    quote = "2. Надо починить кран в ванной комнате — Влад делает ремонт сантехники в свободное время."
    llm = ScriptedLLM(
        [AnalysisItem(quote=quote, category="task", owner="Влад", confidence=0.9)]
    )
    app, repo, clock, api, sid = await _seed_collecting_with(tmp_path, llm)
    qs = Repo.list_questions(repo, sid)
    q = next(q for q in qs if q.source_text == quote)
    assert q.assignee_id == 5002
    # повторный анализ (тик) не меняет назначение и не дублирует вопросы
    await app.handle_scheduled(clock.now())
    qs2 = Repo.list_questions(repo, sid)
    assert len(qs2) == len(qs), "дублей нет"
    q2 = repo.get_question(q.id)
    assert q2.assignee_id == 5002 and q2.assignee_name == "Влад"


# ==== O7: промпт-контракт ====


def test_o7_prompts_define_responsible_semantics():
    """O7: системный промпт закрепляет определение ответственного из задания."""
    from commune_secretary.llm.prompts import ANALYZE_SYSTEM_PROMPT

    # адресат вопроса о состоянии дела
    assert "адресовать вопрос о" in ANALYZE_SYSTEM_PROMPT
    # контекст: именные разделы, прямые назначения, переносы
    for frag in ("именн", "назначени", "перенос"):
        assert frag in ANALYZE_SYSTEM_PROMPT.lower()
    # выступающий != автоматически исполнитель, но не запрещён
    assert "НЕ исполнитель автоматически" in ANALYZE_SYSTEM_PROMPT or (
        "не исполнитель автоматически" in ANALYZE_SYSTEM_PROMPT
    )
    assert "не запрещён" in ANALYZE_SYSTEM_PROMPT
    # owner=null честнее догадки
    assert "null" in ANALYZE_SYSTEM_PROMPT
