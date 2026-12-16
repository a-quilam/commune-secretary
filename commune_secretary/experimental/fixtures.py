"""Синтетические фикстуры для экспериментов и CLI (ТЗ §11.1, §31).

Явно маркируются как synthetic: не являются реальными данными YouGile.
Содержат вымышленные имена, не совпадающие с реальными коммунарами.
"""

from __future__ import annotations

COL_TRANSFER = "b0927c01-5104-48c3-ae93-46cfb1bdfe60"
COL_NEWQ = "04f52f1b-3569-4bf6-aaab-6b3d6cd963ed"
COL_DONE = "d5526f90-f4ee-4f0f-ab8e-7a9d58984643"
COL_IN_WORK = "cb5d65c1-725f-4729-b46e-9103ae074e20"
ST_ASSIGNEE = "067b1910-403f-481f-84a5-2bcc1438ca4d"


def synthetic_meeting_snapshot() -> dict:
    """Синтетический снимок собрания: полный контур данных без сети."""
    payload = {
        "schema_version": "1.0",
        "adapter_version": "0.2.0-alpha1",
        "source_kind": "synthetic",
        "created_at_utc": "2026-12-16T12:00:00+00:00",
        "timezone": "Europe/Moscow",
        "config": {"project": "synthetic", "board_tasks": "board-tasks"},
        "meeting": {
            "date": "2026-12-15",
            "page": {
                "page_uuid": "page-syn-1",
                "title": "Собрание 15.12.2026",
                "content_markdown": (
                    "Ведущий собрания: Тестовый Ведущий\n"
                    "\n"
                    "Присутствуют: Участник А, Участник Б, Участник В\n"
                    "Опоздавшие:\n"
                    "Отсутствуют: Участник Г\n"
                    "\n"
                    "Начало собрания: 21:00\n"
                    "Конец собрания: 23:30\n"
                    "\n"
                    "## Дежурные пункты\n"
                    "\n"
                    "- [ ] Проверка донатов за неделю\n"
                    "- [x] Проверка дежурства\n"
                ),
            },
        },
        "board_events": [
            {
                "event_id": "ev1",
                "timestamp": "2026-12-15T21:10:00+03:00",
                "task_uuid": "task-100",
                "task_public_id": "SYN-100",
                "event_type": "task_moved",
                "previous_column_id": None,
                "new_column_id": COL_NEWQ,
                "previous_value": None,
                "new_value": None,
                "source": "synthetic",
            },
            {
                "event_id": "ev2",
                "timestamp": "2026-12-15T23:00:00+03:00",
                "task_uuid": "task-100",
                "task_public_id": "SYN-100",
                "event_type": "task_moved",
                "previous_column_id": COL_NEWQ,
                "new_column_id": COL_DONE,
                "source": "synthetic",
            },
            {
                "event_id": "ev3",
                "timestamp": "2026-12-15T22:00:00+03:00",
                "task_uuid": "task-200",
                "task_public_id": "SYN-200",
                "event_type": "task_created",
                "source": "synthetic",
            },
        ],
        "tasks": {
            "task-100": {
                "public_id": "SYN-100",
                "title": "Старый вопрос из повестки",
                "description": "14.12 Тестовый участник проверит счётчики",
                "column_id": COL_DONE,
                "completed": True,
                "archived": False,
                "deleted": False,
                "assignee_user_ids": [],
                "stickers": {ST_ASSIGNEE: "Участник А"},
                "created_at": "2026-12-10T10:00:00+03:00",
            },
            "task-200": {
                "public_id": "SYN-200",
                "title": "Новый вопрос собрания",
                "description": "Обсудить расписание дежурств",
                "column_id": COL_NEWQ,
                "completed": False,
                "archived": False,
                "deleted": False,
                "assignee_user_ids": [],
                "stickers": {},
                "created_at": "2026-12-15T22:00:00+03:00",
            },
        },
        "task_histories": {
            "task-100": [
                {
                    "event_id": "ev1",
                    "timestamp": "2026-12-15T21:10:00+03:00",
                    "task_uuid": "task-100",
                    "event_type": "task_moved",
                    "new_column_id": COL_NEWQ,
                },
                {
                    "event_id": "ev2",
                    "timestamp": "2026-12-15T23:00:00+03:00",
                    "task_uuid": "task-100",
                    "event_type": "task_moved",
                    "previous_column_id": COL_NEWQ,
                    "new_column_id": COL_DONE,
                },
            ],
            "task-200": [
                {
                    "event_id": "ev3",
                    "timestamp": "2026-12-15T22:00:00+03:00",
                    "task_uuid": "task-200",
                    "event_type": "task_created",
                },
            ],
        },
        "sticker_definitions": [{"uuid": ST_ASSIGNEE, "title": "Ответственный", "values": []}],
        "completeness": {},
        "errors": [],
    }
    content = {k: v for k, v in payload.items() if k != "content_sha256"}
    from commune_secretary.yougile.snapshots import content_sha256

    payload["content_sha256"] = content_sha256(content)
    return payload


def synthetic_roster():
    """Синтетический реестр участников (не реальные коммунары)."""

    class _M:
        def __init__(self, tid, dn, state="active"):
            self.tg_user_id = tid
            self.display_name = dn
            self.membership_state = state
            self.all_names = []

    return [
        _M(901, "Участник А"),
        _M(902, "Участник Б"),
        _M(903, "Участник В"),
    ]
