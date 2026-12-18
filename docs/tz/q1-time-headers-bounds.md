# ТЗ Q1 — абсолютное время, шапка, исторические границы (ГорСек 0.2.0, P0)

Карточка Kanban: Q1 на доске horsec. Ветка: `feat/yougile-experimental-core` (базовый коммит `6566a76`). Работать прямо в текущем рабочем дереве; **не** переключать ветки, **не** делать push/merge/reset/force, **не** трогать `/opt/*`, systemd, любые токены и `~/.config`. Тесты и код — только с синтетическими данными; никаких сетевых вызовов.

## Контекст (проверено координатором на реальном источнике, read-only)

В YouGile API есть три разных вида времени, которые предыдущая реализация смешивала:

1. **Локальное время шапки собрания** (текст, который пишут люди: «Начало 21:52», «Конец 00:30»). Всегда `Europe/Moscow`. Определяет бизнес-цикл.
2. **Абсолютные события YouGile**: в `raw_event` числовой `timestamp` (миллисекунды UTC, авторитетный), поле `dateTime` — ISO с явным смещением (в декабре наблюдается `+01:00`). Внутри — aware UTC.
3. **Naive-метаданные API**: `createdAt`, `completeAt`, `updatedAt` карточки — строки без зоны. Зона представления API **неизвестна по умолчанию**; в текущем коде ей ошибочно присваивается `Europe/Moscow` (конфиг `naive_timezone`), что даёт сдвиг на 2 часа. Контрольная пара (синтетический аналог реальной): `createdAt = "2026-12-15 22:21:01"`, у события `add` той же карточки `timestamp` → `2026-12-15T21:21:01.907Z`, т.е. `createdAt` соответствует `+01:00`, а не `+03:00`.

Проблемные места в коде (проверить по факту, адреса могут сместиться):

- `commune_secretary/yougile/config.py`: `naive_timezone: str = "Europe/Moscow"` и `naive_tz` — used для интерпретации `createdAt`/`completeAt`/`updatedAt` реального MCP. Также `timezone: str = "Europe/Moscow"` (зона собрания) — это правильно, оставить.
- `commune_secretary/yougile/mcp_source.py`: `_naive()` / `_dt()` / `_event_time()` — парсинг дат; `event_at` берётся то из `timestamp`, то из `dateTime`.
- `commune_secretary/yougile/source.py`: `normalize_task()` (created_at/completed_at/updated_at), `normalize_event()`, `event_at`, `event_dedupe_key`, `MeetingCollector.capture()`.
- `commune_secretary/yougile/snapshot_source.py`: чтение снимков; старые снимки имеют `config.timezone=Europe/Moscow` и `created_at` с `+03:00`.
- `commune_secretary/meeting/header.py`: `parse_header()` — заголовок страницы, начало/конец, граница 06:00.
- `commune_secretary/meeting/timeline.py`: `build_timeline()`.

## Что сделать

### A. Разбор времени (чистые функции; переиспользовать существующие нормализаторы, не дублировать)

- `event_time(raw)`: если `timestamp` — `int` (не `bool`), вернуть `datetime(1970,1,1,tzinfo=UTC) + timedelta(milliseconds=ts)` точно, **без деления через float**; при переполнении — fallback. Иначе `dateTime`: `datetime.fromisoformat(value.replace("Z","+00:00"))`; если naive → `None` (не угадывать зону). Если есть и `timestamp`, и `dateTime` с offset и они расходятся более чем на 2 секунды — приоритет `timestamp` + диагностический код `EVENT_TIME_CONFLICT`. Поддержку явно документированных старых форматов снимков сохранить отдельной веткой (не интерпретировать произвольное число как секунды/миллисекчи угадыванием).
- `parse_api_datetime(raw, verified_tz=None)`: naive-строка без подтверждённой зоны → `None` (не UTC/MSK по умолчанию). С `verified_tz`: проверить fold=0/fold=1 — если offset различается (DST-двусмысленность/несуществующее время) → `None`; проверить round-trip (несуществующее время) → `None`.Aware-строка → `.astimezone(UTC)`. Некорректная дата → `None`.

### B. Конфиг

- `meeting_timezone: str = "Europe/Moscow"` (для шапки; поле `timezone` оставить как alias/совместимость).
- `source_naive_timezone: str | None = None` — зона представления naive-метаданных API. **По умолчанию `None` = неизвестна.** Не брать её из `datetime.now().astimezone()` и не определять по данным процесса. Допускается фиксированное смещение (например `+01:00`) только когда оно подтверждено контрольными парами для данного периода; в конфиге хранить и его provenance.

### C. Снимок: происхождение времени

- В `MeetingCollector.capture()` (или в месте формирования метаданных снимка) записывать: `source_naive_timezone`, `timezone_provenance` (например `unverified`/`control_pairs`/`legacy_assumed`), `timezone_verified_range` (если есть), `captured_at`, `time_algorithm_version`. Ошибка одной naive-даты не обнуляет снимок — влияет только на конкретный вывод, который от неё зависит.
- При наличии достоверного `add`/`done` события для карточки использовать абсолютное время события в исторической модели; исходный `createdAt`/`completeAt` сохранить отдельно (сырой текст).
- **Старые реальные снимки (до этого исправления)**: исходный JSON не менять. При чтении через `SnapshotSource` использовать сырые метаданные и абсолютные события (если есть), ставить диагностический код `LEGACY_SOURCE_TIMEZONE_UNVERIFIED` и пересчитывать зависимые поля при наличии доказательств. Если доказательств нет — `None`/unknown, а не тихое принятие ранее ошибочно размеченного времени. Корректные синтетические фикстуры (где MSK заявлен явно) остаются воспроизводимыми по своему контракту.

### D. Шапка и границы (адаптировать `meeting/header.py` и модуль границ)

- `page_date(title)`: regex `\s*Собрание\s+(\d{1,2})\.(\d{1,2})\.(\d{4})\s*` (fullmatch, `re.I`); допускается ведущий ноль дня/месяца и внешние пробелы; неверная дата (31.02) → `None`. «Шаблон» и похожие названия не подходят.
- `parse_clock(text)`: `\s*(\d{1,2})[:.](\d{2})\s*` → `time`; `""`/`None`/мусор → `None`. Должны работать «22.00», «1:27», пустое и отсутствующее окончание.
- `local_meeting_bounds(day, start_text, end_text)` → `(start, end, cutoff)`: `start = combine(day, st, MSK)`, `end = combine(day, en, MSK)`; если `end < start` → `end += 1 день`; `cutoff = combine(day+1, 06:00, MSK)`. Если `end > cutoff` → аномалия `BOUNDARY_CONFLICT` (не обрезать молча). Равные часы не означают 24 часа — пометить аномалию. Если `end is None` → `MEETING_END_UNKNOWN`, техническое окно `[start, cutoff]`, не писать, что собрание закончилось в 06:00. Если `start is None` — сбор с технической границы дня, принадлежность не подтверждается автоматически, `partial`.
- Выбор страницы: точное совпадение по названию `Собрание D.M.YYYY` для нужной даты; «Шаблон» исключён; **два точных совпадения → `MEETING_PAGE_AMBIGUOUS`** (не брать последнее). Посмотреть, где выбирается страница (вероятно `header.py` / `reconstruction.py` / `experimental/cli.py`), и добавить проверку неоднозначности.

### E. Обязательные тесты (в `tests/yougile/` и `tests/meeting/`, синтетика)

1. naive `2026-12-15 22:21:01` при подтверждённом `+01:00` → `2026-12-15T21:21:01Z` → в MSK `16.12 00:21:01`.
2. То же значение без подтверждённой зоны → `None` + диагностический код.
3. `event_time`: точный timestamp (миллисекунды сохранены), явный offset, `dateTime` расходится с `timestamp` > 2 c → приоритет timestamp + `EVENT_TIME_CONFLICT`, некорректные значения → `None`, bool не считается timestamp.
4. Разные `TZ` процесса не влияют на результат (monkeypatch `time.tzset`/`os.environ['TZ']`); летнее смещение не берётся из декабрьского подтверждения (у `+01:00` нет лета — проверка, что диапазон не распространяется).
5. DST: невалидное/двусмысленное локальное время при `verified_tz` → `None`.
6. `page_date`: «Собрание 1.12.2026», «Собрание 24.11.2026», «Собрание 08.12.2026», «Собрание 15.12.2026», « Собрание 15.12.2026 », «СОБРАНИЕ 15.12.2026»; «Шаблон», «Собрание», «Собрание 32.13.2026» → `None`.
7. `parse_clock`: «22.00», «1:27», «», `None`, «abc» → `None`.
8. `local_meeting_bounds`: 15.12 21:52–00:30 → конец 16.12 00:30 MSK, cutoff 16.12 06:00; 24.11 22.00–1:27 → конец 25.11 01:27; 01.12 21:52–(пусто) → `end=None`, `MEETING_END_UNKNOWN`; 21:52–07:00 → `BOUNDARY_CONFLICT`; 22:00–22:00 → аномалия равных часов.
9. Загрузка старого снимка (синтетический аналог: `config.timezone=Europe/Moscow`, `created_at` с `+03:00`, в raw_event есть `timestamp`): читается, `LEGACY_SOURCE_TIMEZONE_UNVERIFIED`, зависимое поле пересчитано из события, **файл не изменён** (сравнить mtime/хеш до/после).
10. Сборка снимка `MeetingCollector` с fake source: метаданные зоны на месте, naive-поля без подтверждения → `None`, с подтверждённым offset → правильное время.

### Verify (обязательный шаг)

```bash
cd /home/agent/projects/horsec/src
.venv/bin/python -m pytest tests/yougile tests/meeting -q -p no:cacheprovider
.venv/bin/python -m ruff check commune_secretary tests
.venv/bin/python -m ruff format --check $(git diff --name-only 6566a76..HEAD -- '*.py'; git diff --name-only -- '*.py') 2>/dev/null || true
```

Затем thematic-коммит в текущую ветку (`git add` только затронутые файлы; сообщение вида `Q1: separate meeting time, absolute events and naive API metadata`). Запушить нельзя. Commit — с таймаутом ≥ 300 с (pre-commit хуки медленные), либо `--no-verify` только если хуки уже прошли на этом коде.

## Avoid

- Не менять синтетические фикстуры, где MSK заявлен явно и корректно.
- Не менять `meeting/classification.py`, `meeting/decisions.py`, `meeting/protocol.py`, `meeting/rendering.py`, `surveys/*` — это следующие задачи.
- Не «чинить» реальный снимок вручную. Не читать `~/.config/horsec/*`, не выводить и не копировать токены. Не менять `experimental/cli.py` кроме мест, где требуется для границ/выбора страницы.
- Не добавлять сетевые вызовы, LLM, новые CLI-команды. Не использовать sudo, pkill/killall.
