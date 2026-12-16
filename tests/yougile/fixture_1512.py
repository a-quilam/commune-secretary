"""Фикстура собрания 15.12.2026 из фактов спецификации (ТЗ §23).

Ограниченная реконструированная фикстура: содержит ТОЛЬКО документированные
в задании факты (страница RNDM-147, шапка, пять карточек с известными
событиями). НЕ является полным снимком реального собрания: недостающие
карточки, описания и события не выдуманы (ТЗ §23.7).

Маркировка: source_kind = reconstructed_fixture.
"""

from __future__ import annotations

from commune_secretary.yougile.config import (
    COL_DONE,
    COL_NEW_QUESTIONS,
    COL_TRANSFER,
)
from commune_secretary.yougile.snapshots import content_sha256

ST_ASSIGNEE = "067b1910-403f-481f-84a5-2bcc1438ca4d"

PAGE_147 = "923a417b-e09e-4e44-9ca3-2283218609b1"
HEADER_MD = """Ведущий собрания: Илья

Присутствуют: Влад, Яся, Сашкинс, Жанна, Хаэлис, Эдя, Ден, Рома
Опоздавшие:
Отсутствуют: Леша Мультик(?), Аля, Илья

Начало собрания: 21:52
Конец собрания: 00:30
"""

U66, U138, U148, U149, U150 = "u-rndm-66", "u-rndm-138", "u-rndm-148", "u-rndm-149", "u-rndm-150"


def _ev(eid, tsk, ts, etype, prev=None, new=None, pub=None):
    return {
        "event_id": eid,
        "timestamp": ts,
        "task_uuid": tsk,
        "task_public_id": pub,
        "event_type": etype,
        "previous_column_id": prev,
        "new_column_id": new,
        "previous_value": None,
        "new_value": None,
        "source": "spec-facts",
        "raw_event": None,
    }


def meeting_1512_fixture() -> dict:
    """Собрать фикстуру собрания 15.12.2026 из фактов ТЗ §23."""
    events = [
        # RNDM-66: 16.12 00:23 «Перенос»→«Новые вопросы»; 00:25 обратно (§23.1)
        _ev(
            "f1",
            U66,
            "2026-12-16T00:23:00+03:00",
            "task_moved",
            COL_TRANSFER,
            COL_NEW_QUESTIONS,
            "RNDM-66",
        ),
        _ev(
            "f2",
            U66,
            "2026-12-16T00:25:00+03:00",
            "task_moved",
            COL_NEW_QUESTIONS,
            COL_TRANSFER,
            "RNDM-66",
        ),
        # RNDM-138: 16.12 00:25 «Новые вопросы»→«Перенос» (§23.2)
        _ev(
            "f3",
            U138,
            "2026-12-16T00:25:00+03:00",
            "task_moved",
            COL_NEW_QUESTIONS,
            COL_TRANSFER,
            "RNDM-138",
        ),
        # RNDM-148: 15.12 22:16 создана; 16.12 00:25 удалена (§23.3)
        _ev("f4", U148, "2026-12-15T22:16:00+03:00", "task_created", None, None, "RNDM-148"),
        _ev("f5", U148, "2026-12-16T00:25:00+03:00", "task_deleted", None, None, "RNDM-148"),
        # RNDM-149: 00:21 создание; 00:25 в «Готово»; 00:26 переименование; 00:27 выполнена (§23.4)
        _ev("f6", U149, "2026-12-16T00:21:00+03:00", "task_created", None, None, "RNDM-149"),
        _ev(
            "f7",
            U149,
            "2026-12-16T00:25:00+03:00",
            "task_moved",
            COL_NEW_QUESTIONS,
            COL_DONE,
            "RNDM-149",
        ),
        _ev("f8", U149, "2026-12-16T00:26:00+03:00", "task_renamed", None, None, "RNDM-149"),
        _ev("f9", U149, "2026-12-16T00:27:00+03:00", "task_completed", None, None, "RNDM-149"),
        # RNDM-150: создана и удалена после полуночи (§23.5)
        _ev("f10", U150, "2026-12-16T00:20:00+03:00", "task_created", None, None, "RNDM-150"),
        _ev("f11", U150, "2026-12-16T00:22:00+03:00", "task_deleted", None, None, "RNDM-150"),
    ]
    tasks = {
        U66: {
            "public_id": "RNDM-66",
            "title": "Цели Рандома, куда мы движемся?",
            "description": "24.11 Леша спросит у всех и сделает сводку",
            "column_id": COL_TRANSFER,
            "completed": False,
            "archived": False,
            "deleted": False,
            "assignee_user_ids": [],
            "stickers": {},
            "created_at": "2026-11-12T00:00:00+03:00",
            "updated_at": None,
            "url": None,
            "raw": None,
        },
        U138: {
            "public_id": "RNDM-138",
            "title": "Обсудить сообщение о воровстве",
            "description": "Описание содержит контекст первоначального вопроса (из ТЗ §23.2)",
            "column_id": COL_TRANSFER,
            "completed": False,
            "archived": False,
            "deleted": False,
            "assignee_user_ids": [],
            "stickers": {},
            "created_at": "2026-12-08T00:00:00+03:00",
            "updated_at": None,
            "url": None,
            "raw": None,
        },
        U148: {
            "public_id": "RNDM-148",
            "title": "Ремонт",
            "description": None,
            "column_id": None,
            "completed": None,
            "archived": False,
            "deleted": True,
            "assignee_user_ids": [],
            "stickers": {},
            "created_at": "2026-12-15T22:16:00+03:00",
            "updated_at": None,
            "url": None,
            "raw": None,
        },
        U149: {
            "public_id": "RNDM-149",
            "title": "Бан марины:(",
            "description": "Забанили. Илья напишет.",
            "column_id": COL_DONE,
            "completed": True,
            "archived": False,
            "deleted": False,
            "assignee_user_ids": [],
            "stickers": {},
            "created_at": "2026-12-16T00:21:00+03:00",
            "updated_at": None,
            "url": None,
            "raw": None,
        },
        U150: {
            "public_id": "RNDM-150",
            "title": "(название из ТЗ не документировано)",
            "description": None,
            "column_id": None,
            "completed": None,
            "archived": False,
            "deleted": True,
            "assignee_user_ids": [],
            "stickers": {},
            "created_at": "2026-12-16T00:20:00+03:00",
            "updated_at": None,
            "url": None,
            "raw": None,
        },
    }
    histories = {}
    for e in events:
        histories.setdefault(e["task_uuid"], []).append(e)

    payload = {
        "schema_version": "1.0",
        "adapter_version": "0.2.0-alpha1",
        "source_kind": "reconstructed_fixture",
        "created_at_utc": "2026-12-16T14:00:00+00:00",
        "timezone": "Europe/Moscow",
        "config": {
            "project_uuid": "1a1af1b3-3b48-4583-a2e8-9778c19cc970",
            "header_board_uuid": "da6c4568-c432-498e-897e-f70b93d24ead",
            "tasks_board_uuid": "1b889cc6-f953-4697-9e77-80077d24dffa",
            "fixture_note": "ограниченная фикстура из фактов спецификации §23; НЕ полный снимок",
        },
        "meeting": {
            "date": "2026-12-15",
            "page": {
                "page_uuid": PAGE_147,
                "title": "Собрание 15.12.2026",
                "content_markdown": HEADER_MD,
            },
        },
        "board_events": events,
        "tasks": tasks,
        "task_histories": histories,
        "sticker_definitions": [{"uuid": ST_ASSIGNEE, "title": "Ответственный", "values": []}],
        "completeness": {"fixture_partial": "only spec-documented cards/events included"},
        "errors": [],
    }
    content = {k: v for k, v in payload.items() if k != "content_sha256"}
    payload["content_sha256"] = content_sha256(content)
    return payload
