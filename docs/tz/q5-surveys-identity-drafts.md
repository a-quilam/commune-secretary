# ТЗ Q5 — реальные поручения, идентификация, персональные опросы и сводки (ГорСек 0.2.0, §9–11)

Карточка Kanban: Q5 на доске horsec. Ветка `feat/yougile-experimental-core` (после Q1). Работать в текущем рабочем дереве; **не** переключать ветки, **не** делать push/merge/reset/force, **не** трогать `/opt/*`, systemd, токены, `~/.config`, боевую SQLite. Категорически запрещены запросы к Telegram Bot API, реальные отправки, outbox, callback, write-back в YouGile, LLM. Тесты — только синтетика/fake transport. Реальные снимки и реестр — задача координатора, воркеру не передаются.

## Подтверждённые дефекты текущего кода (проверить по факту)

- `experimental/cli.py::_load_roster`: `membership_state` по умолчанию `active`, `can_dm` по умолчанию `True` — permissive defaults. Нет прокидывания `yougile_user_map`.
- `experimental/cli.py::cmd_capture_tasks`: `list(src.list_open_tasks().items)` — теряется признак полноты страницы (`PageResult.complete`), нет пагинации, нет контроля `archived`/`complete`.
- `experimental/cli.py::cmd_simulate_summary`: synthetic responses строятся без фактов доставки; `summary._delivery` считает `RESOLVED` = delivered.
- `yougile/mcp_source.py::list_open_tasks`: один вызов `search_tasks` без пагинации (`nextCursor`). Контракт инструмента (проверено): `projectId, boardId, columnId, assignedUserIds, stickerId, stickerState, deadlineFrom, deadlineTo, createdFrom, createdTo, complete, archived, titleContains, cursor`; ответ — `items, nextCursor, totalItems`.

## Что сделать

### A. Отбор поручений (surveys/task_selection.py, surveys/models.py)

Нормативный классификатор — адаптировать к существующей модели `Task` и конфигу (UUID колонок брать только из `yougile/config.py::YouGileConfig`, не дублировать):

```
Selection: selected | excluded | uncertain
TaskSelectionFacts: correct_board: bool|None, column_id: str|None, complete: bool|None,
                    archived: bool|None, has_explicit_assignment: bool|None,
                    terminal_status_conflict: bool = False
select_task(f, cfg) -> (Selection, code):
  correct_board is False        -> excluded, OTHER_BOARD
  complete is True or archived  -> excluded, COMPLETED_OR_ARCHIVED
  correct_board/complete/archived/column_id is None -> uncertain, SELECTION_FACTS_UNKNOWN
  column in {in_progress, waiting}: terminal_status_conflict -> uncertain, TERMINAL_STATUS_CONFLICT
                                     else -> selected, ACTIVE_COLUMN
  column == free: has_explicit_assignment is True and not conflict -> selected, FREE_WITH_ASSIGNMENT
                  has_explicit_assignment is None or conflict    -> uncertain, FREE_ASSIGNMENT_OR_STATUS_UNKNOWN
                  else -> excluded, FREE_WITHOUT_ASSIGNMENT
  column in known_excluded_columns -> excluded, ASSIGNED_IN_EXCLUDED_COLUMN | EXCLUDED_COLUMN
  else -> uncertain, UNKNOWN_COLUMN
```

- `has_explicit_assignment=True` — непустой текст стикера «Ответственный» **или** ≥1 нативный `assignedUserIds`; `False` — оба источника получены и пусты; `None` — неполные сведения, если явного назначения не найдено. Ошибка чтения стикера ≠ отсутствие ответственного.
- `terminal_status_conflict` — стикер «Статус» = «Готово» при `complete=False` в активной колонке («В работе», «Ждут», «Свободные»). Статусы «Ждет», «В работе» совместимы с открытым поручением — не конфликт.
- «Кто поднял вопрос?» и автор карточки — никогда не источник назначения.
- На каждую рассмотренную карточку — ровно одна строка решения отбора со ссылками на источники. Незавершённые поручения без исполнителя остаются в списке задач, требующих внимания, но не порождают адресата.

### B. Снимок задач (experimental/cli.py, yougile/mcp_source.py, yougile/snapshot_source.py)

- `list_open_tasks()` в MCPSource: пагинация `search_tasks` по `nextCursor` до достоверного конца; результат несёт `complete: bool` (False, если пагинация не завершена/ошибка), `total`, `pages`. Существующий `Result`/`PageResult` расширить совместимо.
- `capture-tasks --mcp`: сохраняет **полный доступный перечень открытых карточек целевой доски** (все колонки, включая неподходящие), `page_complete`, `collected_at` (реальное время получения), `data_origin`, checksum снимка, версию конфигурации; права 0600 с момента создания, каталог 0700, атомарная запись; выходной путь должен быть внутри защищённого каталога (иначе ошибка валидации). Не перезаписывать существующий снимок — новая версия = новый файл.
- В снимке сохранять: uuid, public_id, title, column_id, completed, archived, stickers (uuid→value, сырой текст), assigned_user_ids, description (при необходимости — только для кандидатов), url (если есть). Не читать переписки.
- `capture-tasks --snapshot <file>` читает сохранённый снимок без сети. Никакого fallback MCP→синтетика.

### C. Реестр (experimental/cli.py::_load_roster, surveys/identity.py)

- Убрать permissive defaults: отсутствующее/неизвестное `membership_state` **не** становится `active`; отсутствующее `can_dm` **не** становится `True` (→ `None` = unknown). Не определять доступность DM по наличию имени или положительного ID. `can_dm=True` — сохранённое свидетельство, не гарантия.
- Валидация реестра перед индексированием: дубликат `tg_user_id` с конфликтующими данными — не разрешается выбором последнего; конфликт сохраняется, получатель не допускается. Записи без ID — учитывать как несопоставленные в диагностике. Псевдоним на отсутствующую запись не создаёт участника.
- `yougile_user_map` (YouGile UUID → Telegram ID) — загружается в CLI и прокидывается в планировщик; отсутствующая карта = пустая, без auto-match по именам.

### D. Идентификация (surveys/identity.py, surveys/models.py)

- `normalize_name(raw)`: NFC, схлопывание внешних/внутренних Unicode-пробелов, `casefold()`; `ё` и пунктуация сохраняются.
- `build_name_index(members, explicit_aliases)` → имя → **множество** tg id (не один победитель). Два разных имени одного человека объединяются по `tg_user_id`; два человека с одинаковым именем — неоднозначность.
- Разделитель нескольких ответственных в стикере — только `+`. Не делить по пробелам, запятым, слешам, союзам, дефисам. Пустая часть после `+` — диагностика исходного значения; остальные имена обрабатываются.
- `IdentitySet(ids: frozenset[int], unresolved: tuple[str,...], present: bool, complete: bool = True)`; `merge_assignment_sources(sticker, native)` возвращает (ids, code):
  - не complete у любого → `(), ASSIGNMENT_SOURCE_INCOMPLETE`
  - оба present: unresolved или `ids != ids` → `(), CONFLICTING_ASSIGNMENT`; пусто → `(), ASSIGNMENT_UNRESOLVED`; иначе `SOURCES_MATCH`
  - один present: ни одного → `UNASSIGNED`; unresolved → `ids, PARTIAL_IDENTITY`; иначе `IDENTITY_RESOLVED`
- Конфликт двух источников — карточка целиком: ни один из её возможных адресатов не попадает в доставляемый план; оба множества и неизвестные значения сохраняются.

### E. План (surveys/planning.py)

- Один `SurveyPlanItem` на каждое отобранное поручение, даже без готового адресата. Для каждого назначения: сырой источник, статус идентификации, идентичность (если подтверждена), допуск (`membership.is_admitted` — не менять), `can_dm`, `delivery_eligible` (отдельное поле: `status == resolved` **и** допуск **и** `can_dm is True`), причина исключения (`DM_UNVERIFIED` / `DM_UNAVAILABLE` / `NOT_ADMITTED` / `UNRESOLVED` / `AMBIGUOUS` / `CONFLICTING_ASSIGNMENT`).
- Ключ строки опроса: `(cycle_id, plan_version, task_uuid, tg_user_id)`. Группировка — только по числовому `tg_user_id`. `stable_task_sort_key` — натуральная сортировка публичного ID (`-9` перед `-10`), UUID — tie-breaker; реализовать и протестировать.
- `ready_groups(plan)`: конфликт дублей `task_uuid` → карточка исключается из готового плана + диагностическая запись, остальные опросы не рушатся; идентичный дубль — одна строка; пустой/неизвестный ключ не допускается.
- План ссылается на checksum снимка, версию реестра, `collected_at`, версию правил; `dry_run=true`, `actual_delivery=false`; при неполном снимке — `status=partial`, частичные черновики для доказанных назначений допустимы.

### F. Черновик (normативный вид, точный текст)

```
Опрос по поручениям к собранию DD.MM.YYYY

<Имя>, у тебя N открытых поручений.

1. <Заголовок> (<PUBLIC-ID>)
   Состояние в YouGile: <колонка>
   Ссылка: <подтверждённая ссылка | PUBLIC-ID (ссылка не подтверждена)>
   <краткий исходный контекст — только если нужен; без LLM-пересказа>

2. ...

Отметь актуальное состояние каждого поручения.
При необходимости оставь комментарий.
```

- Одна карточка «В работе/Ждут/Свободные» → «Состояние в YouGile» = название колонки. Сроки не выдумывать. Чужие поручения не подмешивать.
- Файлы `recipient-001.md` (без имён, токенов, path traversal), приватная карта индекса — внутри плана. Машинный артефакт описывает действия существующего UI: доступные статусы и комментарий — только значения действующего enum (`AnswerState`).
- Неподтверждённым адресатам — недоставляемые документы не создаются; вместо этого общий приватный отчёт о несопоставленных назначениях.

### G. Сводка (surveys/summary.py, experimental/cli.py::cmd_simulate_summary)

- Delivery и Answer независимы: `Delivery: not_planned | prepared | failed | unknown | delivered`; `Answer: none | partial | complete`. `RESOLVED`/`can_dm` не доказывают доставку. Ответ без доставки сохраняется в диагностике (`invalid_answer_without_delivery`), без искусственного receipt.
- `aggregate_recipient(rows: tuple[PollFacts,...])` по §11.2 (дубликат `task_uuid` → `ValueError("duplicate expected task")`): `status ∈ {not_polled, answered, partially_answered, no_response}` + раздельные счётчики expected/delivered/completed/partial/no_response/not_planned/prepared/failed_delivery/unknown_delivery/invalid.
- Dry-run без моделирования доставки → все `prepared`, статус `not_polled`, никто не «не ответивший».
- Ответ идентифицируется `(cycle_id, plan_version, task_uuid, tg_user_id)`. Чужой цикл / старая версия / неизвестный UUID / чужой получатель → отвергнут с диагностикой. Повтор идентичного ответа идемпотентен; иной payload — диагностируемый конфликт. Два изменения — по достоверной последовательности событий; при неоднозначности не выбирать.
- Два исполнителя одной задачи — ответы раздельно, не голосуются. Никакого write-back.
- Дедлайн: строго `t < вторник 21:30 MSK` (при `t == deadline` — отвергнуто), через фиксированный `Clock`; не использовать текущее время процесса.
- `simulate-summary`: принимает сценарий (`--scenario <id>`), сохраняет `scenario_id`, `responses_synthetic`, `deliveries_synthetic`, `real_telegram_calls=0`, checksum плана, входные события, ожидаемую/фактическую проекцию сводки. Сценарии §11.3 (1–15) реализовать в тестах; недостающие на реальном плане случаи — на минимальной синтетической фикстуре.

## Verify (обязательный шаг)

```bash
cd /home/agent/projects/horsec/src
.venv/bin/python -m pytest tests/surveys tests/experimental tests/yougile -q -p no:cacheprovider
.venv/bin/python -m ruff check commune_secretary tests
```

Тематический коммит в текущую ветку (`Q5: deterministic assignment selection, identity, plan and summary`), без push. `git add` только затронутые файлы.

## Avoid

- Не менять `meeting/*` (Q1–Q3) и `tg/*`. Не добавлять сетевые методы, callback, outbox, LLM. Не менять `membership.is_admitted`, расписание, боевой UI.
- Не читать `~/.config/horsec/*`, не выводить/копировать токены, не трогать SQLite. sudo/pkill запрещены.
- Публичные интерфейсы существующих модулей сохранять, если это не мешает исправлению дефекта; при расширении моделей — обратная совместимость.
