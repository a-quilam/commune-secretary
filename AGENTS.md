# AGENTS.md — правила проекта «Распределённый секретарь коммуны»

Проект: сессионный Telegram-бот, который раз в неделю собирает статусы открытых
вопросов у участников и публикует актуализированный протокол.

## Главные правила

1. **Время** — только через инжектируемый `Clock` (`commune_secretary/clock.py`).
   Никаких `datetime.now()` вне `storage.utcnow_iso`/`SystemClock`. В тестах время
   заморожено (`FakeClock`).
2. **Сеть** — только в `commune_secretary/tg/api.py` и `llm/openai_compat.py`.
   Тесты никогда не выходят в сеть: `tests/fake_env.FakeApi` реализует контракт
   BotApi, LLM — `MockLLM`.
3. **Исходный текст протокола неприкосновенен.** LLM и рендерер добавляют маркеры
   и статусы, но не переписывают текст вопросов. `Question.source_text` — дословно.
4. **Идемпотентность**: повтор update не меняет состояние (`repo.claim_update`).
   Снимок дедлайна создаётся один раз (`snapshots` уникальна по session_id).
5. **Границы**: ответы принимаются строго ДО вторника 21:30 MSK (`t < deadline`).
   Публикация начинается сразу после фиксации.
6. **Сессионность**: одна сессия = один недельный цикл. Никаких реестров задач
   между сессиями; после публикации сессионные данные очищаются.
7. **Тесты не ослабляются ради зелёного цвета.** Упавший тест — повод чинить код
   или честно фиксировать дефект в отчёте.
8. Ошибки одного вопроса не должны ломать обработку остальных.

## Структура и контракты модулей

```
commune_secretary/
  domain.py     — типы: Status, Category, SessionState, Member, SourceMessage,
                  Question, Session, Screen/Btn, кодек callback_data
                  (encode_q/decode_cb: "q<qid>:<ver>:<act>[:<arg>]")
  clock.py      — Clock/SystemClock/FakeClock; compute_cycle(now) -> CycleBounds
                  (start=вт 22:00, end=след. вт 21:30, reminder=ср 06:00,
                  analysis=вт 12:00)
  config.py     — Settings.from_env(); префикс SECRETARY_*; .env грузится один раз
  storage.py    — Repo(sqlite3): члены, updates, sessions, protocol_messages,
                  questions (version++ при любом изменении), ui_state,
                  poll_delivery, snapshots, outbox, event_log,
                  update_queue и processed_callbacks (долговечная очередь
                  входящих updates и дедуп callback через рестарт)
  ingest.py     — нормализация update -> SourceMessage; score_protocol(msg);
                  select_protocol(messages) — выбор актуального протокола
  parser.py     — extract_blocks(text) -> list[Block(index, text, heading)]:
                  детерминированное разбиение, конкатенация блоков == исходный
                  текст (сепараторы учитываются); принадлежность блока месту
                  в документе — якорь "block:<i>"
  matcher.py    — сопоставление имён LLM-ответа зарегистрированным участникам
                  (нормализация, падежи/псевдонимы, диффузное совпадение)
  llm/base.py   — схемы pydantic (Block, AnalysisItem, ClassificationResult)
                  и абстрактный LLMClient (единственный путь — analyze_protocol)
  llm/mock.py   — детерминированный fake-LLM (правила в TASK/DECISION/DISCUSSION
                  patterns); результат воспроизводим
  llm/openai_compat.py — реальный OpenAI-compatible вызов (structured JSON,
                  валидация pydantic, таймаут, LLMError при сбое)
  scheduler.py  — SessionFlow: переходы недельного цикла по Clock
                  (start/reminder/analysis/deadline/publish/close), идемпотентно
  renderer.py   — build_final_document(snapshot) -> FinalDoc(text, is_long):
                  исходные блоки в исходном порядке + маркеры статусов
  publisher.py  — outbox-публикация: <=4096 симв. sendMessage, иначе .txt файл;
                  повтор из снимка при сбое; дедупликация через outbox.status
  ui/screens.py — ЧИСТЫЕ функции экранов: text + keyboard, без Telegram
  ui/controller.py — машина экранов: handle_callback/handle_text/handle_start;
                  проверки адресата/версии/дедлайна; результаты — Screen и
                  списки побочных действий
  tg/api.py     — BotApi (httpx): sendMessage/editMessageText/sendDocument/
                  answerCallbackQuery/deleteMessage/getChatMember/getMe/getUpdates
  tg/rich_adapter.py — rich_message: типизированный разбор входящих блоков,
                  исходящий sendRichMessage с проверкой и откатом на файл
  tg/poller.py  — long polling, фильтр allowed_updates, offset продвигается
                  только по принятым (durable) updates; дедупликация
  app.py        — App: связывает всё; handle_update(); handle_scheduled(now);
                  при старте восстановление сессии и таймеров
tests/
  fake_env.py   — FakeApi, FakeClock, конструкторы update, Harness
  fixtures/     — протоколы-примеры, golden_questions.py (30 эталонных вопросов)
```

## Контракты UI (для UX-инженера)

- Допуск (P0-авторизация): единый источник — `membership.is_admitted(member,
  admin_id)`. Рабочие функции (экраны, кнопки, ввод) открыты только записям
  с реальным Telegram ID и `membership_state == ACTIVE`, либо самому
  суперадмину (`SECRETARY_ADMIN_USER_ID`, проверка по числовому ID).
  `/start` регистрирует всех, но новых не-админов создаёт как PENDING; допуск
  выдаёт суперадмин через «⚙️ Администрирование → ⏳ Ожидают» (`aw`/`ay:<uid>`).
  Проверка выполняется на сервере для КАЖДОГО действия.
- Один основной редактируемый экран на пользователя (`ui_state.message_id`).
- callback_data ≤ 64 байт, формат из domain.py. Действия над вопросом:
  `st:<код>` статус, `nt` не-задача, `cm` комментарий, `fw:<страница>`,
  `to:<uid>` передача, `nx`/`pv` навигация, а также `op` — открыть вопрос
  из списка (только чтение, без проверки версии).
- Проверки при действии над вопросом: активная сессия в состоянии COLLECTING,
  `now < deadline`, `assignee_id == user_id`, `q.version == ver из callback`.
  Несовпадение → `alert` «Устарело», экран перерисовывается текущим состоянием,
  мутации нет.
- Статусы выбираются кнопкой и применяются немедленно (без кнопки «Сохранить»).
- Комментарий: режим ввода, обычное сообщение; при ошибке сохранения
  пользовательский текст не удаляется.
- Передача вопроса: список зарегистрированных участников, 8 на страницу,
  пагинация без лимита передач; статус сбрасывается в no_answer, версия++,
  новому адресату отправляется уведомление в личку.
- «Это не задача»: not_task=1, категорию выбирает УЧАСТНИК кнопкой
  (`nc:r` decision | `nc:d` discussion); LLM в этом сценарии не вызывается.
- Когда отвечены все вопросы — экран «✅ Всё готово».

## Контракты Telegram-инженера

- `BotApi` принимает/возвращает dict'ы как настоящий Telegram Bot API.
- Ошибки — `TelegramError(status, description)`.
- Rich Messages: входящие `rich_message` разбираются в `TextBlock` без потери
  порядка; исходящие — `sendRichMessage` при `use_rich in (auto, on)`, при
  404/ошибке — откат на sendDocument с журналированием события. Молчаливой
  подмены rich->text нет.
- Публикация в целевой топик всегда с `message_thread_id`.

## Контракты ИИ-инженера

- `parser.extract_blocks`: разбиение по пустым строкам/маркированным строкам;
  ШАПКА (дата, присутствующие, время) помечается heading'ом; числа-маркеры
  («1.» «—» «•») сохраняются В тексте блока дословно.
- `matcher.match(name, members)`: нормализация (нижний регистр, «ё»->«е»,
  обрезка падежных окончаний не требуется — используем name_variants).
- `openai_compat`: запрос — chat.completions со строгой JSON-схемой
  (response_format=json_schema, strict); ответ валидируется ClassificationResult;
  ошибки -> LLMError (не падение). Единственный метод — analyze_protocol.
- `golden_questions.py`: 30 эталонных вопросов с ручной разметкой
  (text, expected_category, expected_owner, comment). Написан ДО прогона
  реальной модели; менять после прогона запрещено (фиксируется diff в отчёте).

## Правила тестов

- Группы: A расписание, B Telegram/хранение, C классификация (+30 золотых),
  D UX/переадресация, E публикация, F полные сценарии. Всего ≥ 60.
- Имена файлов: tests/test_a_schedule.py, test_b_transport.py, test_c_classify.py,
  test_d_ux.py, test_e_publish.py, test_f_scenarios.py, test_hygiene.py,
  tests/test_s_release.py (харденинг релиза: авторизация, LLM-пути, надёжность).
- Время задаются через `FakeClock.set_msk(weekday, hh, mm)`.
- Никаких снов/таймингов на реальное время.
- Проверяем результат (содержимое БД, экранов, документа), не только отсутствие
  исключений.

## Владение файлами (параллельная работа)

- Ведущий (main): domain, clock, config, storage, ingest, scheduler, renderer,
  publisher, app, __main__, demo, conftest, fake_env, test_f, документация.
- Telegram Engineer: commune_secretary/tg/**, tests/test_b_transport.py
- AI & Documents Engineer: parser.py, matcher.py, llm/openai_compat.py,
  tests/fixtures/(golden_questions.py, protocols/*), tests/test_c_classify.py
- UX Engineer: ui/screens.py, ui/controller.py, tests/test_d_ux.py
- QA Engineer: tests/test_a_schedule.py, tests/test_e_publish.py
Файлы другого владельца не редактировать; замечания — в отчёт.

## Git

- Осмысленные коммиты по модулям; не коммитить .env, *.db, .venv.
- Никаких push.
