# Развёртывание «Секретаря коммуны» на VPS

Документ описывает установку на чистый VPS (Debian/Ubuntu), запуск под systemd,
резервное копирование SQLite и разделение тестового и рабочего ботов.
Секреты (`.env`, токены) в git НЕ хранятся.

---

## 1. Что нужно

- VPS с исходящим HTTPS (Telegram API + LLM API).
- Если выход в сеть идёт через прокси (в `.env` есть
  `HTTP_PROXY/HTTPS_PROXY=http://127.0.0.1:3130`), прокси должен быть поднят
  ДО старта сервиса. Юнит systemd намеренно НЕ ограничивает исходящую сеть
  (`IPAddressDeny`/`Allow` не заданы), иначе петлевой прокси был бы отрезан.
- Python 3.11+ и `python3-venv`.
- Выделенный пользователь `horsec` (без sudo, без shell-задач):

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin horsec
```

## 2. Код и окружение

```bash
sudo -u horsec git clone <repo-url> /home/horsec/commune-secretary
cd /home/horsec/commune-secretary
sudo -u horsec python3 -m venv .venv
sudo -u horsec .venv/bin/pip install -r requirements.txt
```

## 3. Конфигурация

```bash
sudo -u horsec cp .env.example .env
sudo -u horsec chmod 600 .env
sudo -u horsec nano .env           # заполнить токен, chat_id, thread_id и т.д.
```

Обязательные переменные и предохранители:

| Переменная | Назначение |
|---|---|
| `SECRETARY_BOT_TOKEN` | токен бота от @BotFather |
| `SECRETARY_TARGET_CHAT_ID` / `SECRETARY_TARGET_THREAD_ID` | группа и топик публикации |
| `SECRETARY_ADMIN_USER_ID` | **суперадмин**: единственный, кто допускает участников |
| `SECRETARY_LIVE=yes` | предохранитель: без него бот не стартует в рабочем режиме |
| `SECRETARY_LLM_MODE` | `real` — только реальный API, `mock` — оффлайн-заглушка |
| `SECRETARY_LLM_API_KEY` | ключ LLM (для `real`) |
| `SECRETARY_TEST_ONLY=yes` | тестовый режим: недельный планировщик выключен |
| `HTTP_PROXY` / `HTTPS_PROXY` | прокси, если требуется на VPS |

Каталог данных (`SECRETARY_DB_PATH`, по умолчанию `data/secretary.db`) создаётся
автоматически и должен быть доступен на запись только пользователю `horsec`.

## 4. Запуск

```bash
sudo cp systemd/commune-secretary.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now commune-secretary
sudo systemctl status commune-secretary
journalctl -u commune-secretary -f
```

Юнит запускается от `horsec`, жёстко ограничен по правам
(`NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome=read-only`,
`PrivateTmp`, пустой `CapabilityBoundingSet`) и по ресурсам
(`MemoryMax=512M`, `TasksMax=64`, `LimitNOFILE=4096`). На запись открыт только
каталог приложения (`ReadWritePaths=/home/horsec/commune-secretary`) — БД,
outbox-файлы и локальные бэкапы.

## 5. Резервное копирование SQLite

Бот сам делает консистентный снимок БД перед миграцией при старте
(`backup_db` → `secretary.db.backup-YYYYmmddHHMMSS.db`, API `sqlite3.backup`,
безопасно при открытом WAL).

Внешний ежедневный бэкап (без остановки сервиса):

```bash
sudo -u horsec sqlite3 /home/horsec/commune-secretary/data/secretary.db \
  ".backup '/home/horsec/commune-secretary/data/backup-$(date +%F).db'"
```

`sqlite3 .backup` тоже использует online-backup и не мешает работающему боту.
Хранить копии вне каталога приложения, ротацию — по дате.

## 6. Восстановление

```bash
sudo systemctl stop commune-secretary
sudo -u horsec cp data/backup-2026-11-16.db data/secretary.db
sudo -u horsec rm -f data/secretary.db-wal data/secretary.db-shm
sudo systemctl start commune-secretary
```

Перед заменой сохранить текущую БД (`cp secretary.db secretary.db.before-restore`)
— откат должен быть возможен.

## 7. Тестовый и рабочий боты

Полностью независимые экземпляры — разные боты, чаты и БД:

| | Тестовый | Рабочий |
|---|---|---|
| Бот | `@horsecTEST_bot` | `@horsec_bot` |
| Чат/топик | тестовый `SECRETARY_TEST_CHAT_ID`/`_THREAD_ID` | «ИТОГИ собраний» |
| БД | отдельный файл | отдельный чистый файл |
| Команды | `/test_start`, `/test_finish` (только инициатор) | команды `/test_*` недоступны |

Правила:

- рабочему боту НЕ включаются `SECRETARY_TEST_*`; тестовые команды в целевом
  чате отвечают «Команды: /start — регистрация»;
- из тестового окружения в рабочее НЕ переносятся сессии, ответы и `outbox`
  (делать рабочую БД с нуля);
- рабочий токен не копируется в тестовый и наоборот.

## 8. Обновление кода

```bash
cd /home/horsec/commune-secretary
sudo -u horsec git pull --ff-only
sudo -u horsec .venv/bin/pip install -r requirements.txt
sudo systemctl restart commune-secretary
```

Миграции схемы применяются автоматически при старте (с предварительным
бэкапом, см. §5).
