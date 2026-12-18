"""Центральная конфигурация идентификаторов YouGile (ТЗ §8.5).

UUID — устойчивые идентификаторы, названия — человекочитаемое представление.
Логика привязывается к UUID, никогда к тексту названия. Изменение конфигурации
YouGile не должно молча переключать обработку на одноимённую чужую доску:
poll_unexpected_entities для этого.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Column:
    uuid: str
    title: str


@dataclass(frozen=True)
class Sticker:
    uuid: str
    title: str


@dataclass(frozen=True)
class YouGileConfig:
    """Идентификаторы проекта РанДом Культуры в YouGile (ТЗ §8).

    Значения из утверждённого задания; при доступе подлежат сверке
    (list_stickers для стикера «Отношения», ТЗ §8.4).
    """

    project_uuid: str = "1a1af1b3-3b48-4583-a2e8-9778c19cc970"
    project_title: str = "РанДом Культуры"
    project_key: str = "RNDM"

    header_board_uuid: str = "da6c4568-c432-498e-897e-f70b93d24ead"
    header_board_title: str = "Шапка"

    tasks_board_uuid: str = "1b889cc6-f953-4697-9e77-80077d24dffa"
    tasks_board_title: str = "Задачи"

    # Q1 §B: зона собрания — локальное время шапки («Начало 21:52», «Конец
    # 00:30» пишут люди). Именно она определяет бизнес-цикл.
    meeting_timezone: str = "Europe/Moscow"
    # прежнее имя поля зоны собрания — alias/совместимость
    timezone: str = "Europe/Moscow"

    # Q1 §B: зона представления naive-метаданных API (createdAt/completeAt/
    # updatedAt). По умолчанию None = НЕИЗВЕСТНА: не берётся из локальной зоны
    # процесса и не определяется по данным процесса;
    # naive-штампы без подтверждённой зоны читаются как None (timeparse).
    # Фиксированное смещение (например "+01:00") допускается только после
    # подтверждения контрольными парами; происхождение хранится рядом.
    source_naive_timezone: str | None = None
    source_naive_timezone_provenance: str = "unverified"  # unverified|control_pairs|legacy_assumed

    # Q3 §A: подтверждённая team base для ссылок на карточки (ТЗ §6.1).
    # Конкретный team-slug в код не попадает: значение задаётся локальным
    # не секретным конфигом владельца; происхождение фиксируется рядом
    # (owner_copied_link | ui_confirmed | unverified). Без базы ссылки
    # не генерируются — только публичный ID и «Ссылка не подтверждена».
    team_base: str | None = None
    team_base_provenance: str = "unverified"

    columns: tuple[Column, ...] = (
        Column("b0927c01-5104-48c3-ae93-46cfb1bdfe60", "Перенос"),
        Column("04f52f1b-3569-4bf6-aaab-6b3d6cd963ed", "Новые вопросы"),
        Column("4feb2e81-42c6-4763-80b2-bb2fedb99c74", "Свободные задачи"),
        Column("f8100c1d-fb77-4224-aaab-17b56c3a3dc0", "Ждут"),
        Column("cb5d65c1-725f-4729-b46e-9103ae074e20", "В работе"),
        Column("d5526f90-f4ee-4f0f-ab8e-7a9d58984643", "Готово"),
        Column("d7e5e79c-404c-413f-890a-af80cf871a16", "Обсуждено"),
    )

    stickers: tuple[Sticker, ...] = (
        Sticker("40856c96-3262-4eb5-9c52-541c10be7c57", "Приоритет"),
        Sticker("e4602ef0-0728-4e72-a9f3-f4f3af31811d", "Статус"),
        Sticker("067b1910-403f-481f-84a5-2bcc1438ca4d", "Ответственный"),
        Sticker("ffc60111-b5d0-4f03-b354-1721f00c89dd", "Кто поднял вопрос?"),
        Sticker("c8eb1ced-e7ff-41bb-9a72-170f8f858a65", "Благоустройство"),
        Sticker("d4f45580-f1cb-48cd-8da5-8cef24a65efd", "Соцсети"),
        Sticker("fbcaa327-d152-4999-bb26-69f8987f7691", "Ремонт"),
        Sticker("49f6cdde-2e84-44de-8b44-547a94508c6c", "Мероприятия"),
        Sticker("cb6bf866-311a-4c79-84f3-223016f7d42b", "Долгая беседа"),
        Sticker("72b189d2-ad01-41bf-86c7-4fb200e094f3", "Отношения"),
    )

    # ==== Производные индексы (UUID -> название) ====

    def column_title(self, uuid: str) -> str | None:
        for c in self.columns:
            if c.uuid == uuid:
                return c.title
        return None

    def sticker_title(self, uuid: str) -> str | None:
        for s in self.stickers:
            if s.uuid == uuid:
                return s.title
        return None

    def column_by_title(self, title: str) -> Column | None:
        t = title.strip().lower()
        for c in self.columns:
            if c.title.strip().lower() == t:
                return c
        return None

    def sticker_by_title(self, title: str) -> Sticker | None:
        t = title.strip().lower()
        for s in self.stickers:
            if s.title.strip().lower() == t:
                return s
        return None


# ==== Идентификаторы конкретных колонок (часто используемые) ====

COL_TRANSFER = "b0927c01-5104-48c3-ae93-46cfb1bdfe60"  # Перенос
COL_NEW_QUESTIONS = "04f52f1b-3569-4bf6-aaab-6b3d6cd963ed"  # Новые вопросы
COL_FREE_TASKS = "4feb2e81-42c6-4763-80b2-bb2fedb99c74"  # Свободные задачи
COL_WAITING = "f8100c1d-fb77-4224-aaab-17b56c3a3dc0"  # Ждут
COL_IN_WORK = "cb5d65c1-725f-4729-b46e-9103ae074e20"  # В работе
COL_DONE = "d5526f90-f4ee-4f0f-ab8e-7a9d58984643"  # Готово
COL_DISCUSSED = "d7e5e79c-404c-413f-890a-af80cf871a16"  # Обсуждено


@dataclass
class SourceDiagnostics:
    """Накопитель диагностических записей (ТЗ §30).

    Каждая запись: стабильный код, серьёзность, ссылка на объект, описание,
    влияние на полноту. Секреты запрещены. Используется во всех подсистемах.
    """

    WARNING = "warning"
    INFO = "info"
    ERROR = "error"

    entries: list[dict] = field(default_factory=list)

    def add(
        self,
        code: str,
        message: str,
        *,
        severity: str = "warning",
        entity: str | None = None,
        entity_id: str | None = None,
        impact: str | None = None,
        remediation: str | None = None,
    ) -> dict:
        entry = {
            "code": code,
            "severity": severity,
            "message": message,
            "entity": entity,
            "entity_id": entity_id,
            "impact": impact,
            "remediation": remediation,
        }
        self.entries.append(entry)
        return entry

    def has_errors(self) -> bool:
        return any(e["severity"] == self.ERROR for e in self.entries)

    def codes(self) -> list[str]:
        return sorted({e["code"] for e in self.entries})
