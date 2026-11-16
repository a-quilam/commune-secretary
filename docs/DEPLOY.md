# Развёртывание «Секретаря коммуны» на VPS

Документ описывает установку на чистый VPS (Debian/Ubuntu), запуск под systemd,
резервное копирование SQLite и разделение тестового и рабочего ботов.
Секреты в git НЕ хранятся.

## 0. Раскладка каталогов (изоляция кода от записей службы)

| Каталог | Назначение | Права процесса бота |
|---|---|---|
| `/opt/horsec` | код репозитория + виртуальное окружение (`.venv`) | **только чтение** |
| `/var/lib/horsec` | SQLite (`secretary.db`), WAL/SHM, outbox-файлы, локальные бэкапы | **чтение-запись** |
| `/etc/horsec` | конфигурация и секреты (`secretary.env`) | **только чтение** |

Процесс бота физически не может менять собственный код и venv: юнит не открывает
`/opt/horsec` на запись (`ProtectSystem=strict`, единственный `ReadWritePaths` —
`/var/lib/horsec`). Секреты лежат вне рабочего дерева Git.

---

## 1. Что нужно

- VPS с исходящим HTTPS (Telegram API + LLM API).
- Python 3.11+ и `python3-venv`.
- Выделенный пользователь `horsec` (без sudo, без shell-задач):

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin horsec
```

TODO (инфраструктура VPS, НЕ часть этого репозитория): если выход в сеть идёт
через прокси, поднимите его отдельно до старта службы. На чистом VPS прокси
`127.0.0.1:3130` НЕ существует — его устанавливают и настраивают вручную, а
`HTTPS_PROXY`/`HTTP_PROXY` прописывают в `/etc/horsec/secretary.env` (см. §3).
Юнит systemd намеренно НЕ ограничивает исходящую сеть (`IPAddressDeny`/`Allow`
не заданы), иначе петлевой прокси был бы отрезан.

## 2. Код и окружение (в `/opt/horsec`, только для чтения для бота)

```bash
sudo mkdir -p /opt/horsec
sudo chown root:root /opt/horsec
sudo -u root git clone <repo-url> /opt/horsec
cd /opt/horsec
sudo -u root python3 -m venv .venv
sudo -u root .venv/bin/pip install -r requirements.txt
# код и venv принадлежат root и боту доступны только на чтение
sudo chown -R root:root /opt/horsec
sudo chmod -R a+rX,go-w /opt/horsec
```

## 3. Конфигурация и секреты (в `/etc/horsec`, вне Git)

```bash
sudo mkdir -p /etc/horsec
sudo chown root:horsec /etc/horsec
sudo chmod 750 /etc/horsec
sudo cp /opt/horsec/.env.example /etc/horsec/secretary.env
sudo chown root:horsec /etc/horsec/secretary.env
sudo chmod 640 /etc/horsec/secretary.env
sudo nano /etc/horsec/secretary.env   # заполнить токен, chat_id, thread_id, admin id
```

Обязательные переменные и предохранители:

| Переменная | Назначение |
|---|---|
| `SECRETARY_BOT_TOKEN` | токен бота от @BotFather |
| `SECRETARY_TARGET_CHAT_ID` / `SECRETARY_TARGET_THREAD_ID` | группа и топик публикации |
| `SECRETARY_ADMIN_USER_ID` | **обязателен**: суперадмин, единственный, кто допускает участников. Без него служба НЕ стартует (открытого режима нет) |
| `SECRETARY_LIVE=yes` | предохранитель: без него бот не стартует в рабочем режиме |
| `SECRETARY_LLM_MODE` | `real` — только реальный API, `mock` — оффлайн-заглушка |
| `SECRETARY_LLM_API_KEY` | ключ LLM (для `real`) |
| `SECRETARY_TEST_ONLY=yes` | тестовый режим: недельный планировщик выключен |
| `HTTPS_PROXY` / `HTTP_PROXY` | прокси, если он настроен на этом VPS (см. §1) |

Рабочие данные размещаются в `/var/lib/horsec` — каталог создаётся и должен
принадлежать пользователю `horsec`:

```bash
sudo mkdir -p /var/lib/horsec
sudo chown horsec:horsec /var/lib/horsec
sudo chmod 700 /var/lib/horsec
```

Юнит задаёт `SECRETARY_DB_PATH=/var/lib/horsec/secretary.db` явно: путь в
`Environment=` перекрывает значение из `EnvironmentFile=`, поэтому данные
гарантированно попадают в каталог, доступный на запись.

## 4. Запуск

```bash
sudo cp /opt/horsec/systemd/commune-secretary.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now commune-secretary
sudo systemctl status commune-secretary
journalctl -u commune-secretary -f
```

Юнит запускается от `horsec`, жёстко ограничен по правам
(`NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome=read-only`,
`PrivateTmp`, пустой `CapabilityBoundingSet`) и по ресурсам
(`MemoryMax=512M`, `TasksMax=64`, `LimitNOFILE=4096`). На запись открыт ровно
один каталог — `/var/lib/horsec` (`ReadWritePaths=/var/lib/horsec`); код
(`/opt/horsec`) и секреты (`/etc/horsec`) процессу доступны только на чтение.

## 5. Резервное копирование SQLite

Бот сам делает консистентный снимок БД перед миграцией при старте
(`backup_db` → `secretary.db.backup-YYYYmmddHHMMSS.db`, API `sqlite3.backup`,
безопасно при открытом WAL).

Внешний ежедневный бэкап (без остановки сервиса):

```bash
sudo -u horsec sqlite3 /var/lib/horsec/secretary.db \
  ".backup '/var/lib/horsec/backup-$(date +%F).db'"
```

`sqlite3 .backup` тоже использует online-backup и не мешает работающему боту.
Хранить копии вне каталога кода; ротацию — по дате.

## 6. Восстановление

```bash
sudo systemctl stop commune-secretary
sudo -u horsec cp /var/lib/horsec/backup-2026-11-16.db /var/lib/horsec/secretary.db
sudo -u horsec rm -f /var/lib/horsec/secretary.db-wal /var/lib/horsec/secretary.db-shm
sudo systemctl start commune-secretary
```

Перед заменой сохранить текущую БД (`cp secretary.db secretary.db.before-restore`)
— откат должен быть возможен. После восстановления из старой копии запускаются
миграции схемы (с предварительным бэкапом, см. §5).

## 7. Тестовый и рабочий боты

Полностью независимые экземпляры — разные боты, чаты, БД и каталоги данных.

| | Тестовый | Рабочий |
|---|---|---|
| Бот | `@horsecTEST_bot` | `@horsec_bot` |
| Чат/топик | тестовый `SECRETARY_TEST_CHAT_ID`/`_THREAD_ID` | «ИТОГИ собраний» |
| Каталог данных | отдельный (`/var/lib/horsec-test`) | `/var/lib/horsec` |
| БД | отдельный файл | отдельный чистый файл |
| Команды | `/test_start`, `/test_finish` (только инициатор) | команды `/test_*` недоступны |

Правила:

- рабочему боту НЕ включаются `SECRETARY_TEST_*`; тестовые команды в целевом
  чате отвечают «Команды: /start — регистрация»;
- из тестового окружения в рабочее НЕ переносятся сессии, ответы и `outbox`
  (рабочая БД делается с нуля);
- рабочий токен не копируется в тестовый и наоборот;
- для тестового экземпляра создаётся отдельный юнит с тем же шаблоном, но
  своими `EnvironmentFile=/etc/horsec/secretary-test.env` и
  `ReadWritePaths=/var/lib/horsec-test`.

## 8. Обновление кода

Код в `/opt/horsec` принадлежит root, поэтому обновление выполняется от root,
затем служба перезапускается:

```bash
cd /opt/horsec
sudo git pull --ff-only
sudo .venv/bin/pip install -r requirements.txt
sudo systemctl restart commune-secretary
```

Миграции схемы применяются автоматически при старте (с предварительным
бэкапом, см. §5). Каталог данных `/var/lib/horsec` обновлением кода НЕ
затрагивается: код и рабочие данные разделены.
