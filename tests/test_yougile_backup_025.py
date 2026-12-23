import json
import tempfile
import unittest
from pathlib import Path

from commune_secretary.yougile_backup import (
    BackupError,
    all_items,
    atomic_write,
    collect,
    encode,
    get_page,
    get_task,
    group_copy,
    pages,
)

P = "project-1"
B = "board-1"
K = "kb-1"
T = "task-1"
D = "doc-1"


def task(**kw):
    return {
        "id": T,
        "projectId": P,
        "boardId": B,
        "title": "Задача",
        "description": "<p>Решили</p>",
        "archived": False,
        "complete": True,
        "messagesCount": 0,
        "messages": [],
        **kw,
    }


def doc(**kw):
    return {
        "id": D,
        "projectId": P,
        "boardId": K,
        "title": "Шапка",
        "updatedAt": "2026-12-23 02:35:00",
        "content": "Текст",
        **kw,
    }


class Fake:
    def __init__(self):
        self.calls = []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        out = {"nextCursor": None}
        if tool == "get_project_tree":
            return {
                **out,
                "projects": [
                    {
                        "id": P,
                        "boards": [
                            {"id": B, "title": "Задачи"},
                            {"id": K, "type": "knowledgeBase"},
                        ],
                    }
                ],
                "totalProjects": 1,
            }
        if tool == "search_tasks":
            assert args["projectId"] == P and args["boardId"] == B and args["complete"] is None
            items = [] if args["archived"] else [task()]
            return {**out, "items": items, "totalItems": len(items)}
        if tool == "get_task_data":
            return {**out, "taskFullInfo": task()}
        if tool == "kb_list_pages":
            return {**out, "pages": [{"id": D, "boardId": K}], "totalPages": 1}
        if tool == "kb_get_page":
            return {**out, "page": doc()}
        if tool == "list_stickers":
            return {
                **out,
                "availableStickers": [{"id": "s", "availableStates": ["A", "B"]}],
                "totalStickers": 1,
            }
        if tool == "get_event_history":
            assert args["filters"]["located"] in [[B], [K]]
            return {**out, "events": []}
        raise AssertionError(tool)


def run(fake):
    return collect(
        fake,
        project_id=P,
        cycle_date="2026-12-22",
        history_start="2026-12-15T06:00:00+03:00",
        history_end="2026-12-23T06:00:00+03:00",
        phase="after",
        clock=lambda: "2026-12-23T03:00:00Z",
    )


class BackupTests(unittest.TestCase):
    def test_project_full(self):
        f = Fake()
        s = run(f)
        self.assertTrue(s["complete_for_requested_scope"])
        self.assertEqual(len(s["boards"]), 2)
        self.assertEqual(s["boards"][0]["tasks"][0]["description"], "<p>Решили</p>")
        self.assertEqual(s["boards"][1]["pages"][0]["content"], "Текст")
        self.assertEqual([a["archived"] for k, a in f.calls if k == "search_tasks"], [False, True])

    def test_cursor_repeat(self):
        with self.assertRaises(BackupError):
            list(pages(lambda *a: {"nextCursor": "x"}, "test", {}))

    def test_missing_cursor(self):
        with self.assertRaises(BackupError):
            list(pages(lambda *a: {}, "test", {}))

    def test_total_mismatch(self):
        with self.assertRaises(BackupError):
            all_items(
                lambda *a: {"nextCursor": None, "items": [], "totalItems": 2},
                "test",
                {},
                "items",
                total_key="totalItems",
            )

    def test_total_bool(self):
        with self.assertRaises(BackupError):
            all_items(
                lambda *a: {"nextCursor": None, "items": [], "totalItems": False},
                "test",
                {},
                "items",
                total_key="totalItems",
            )

    def test_chat_pagination(self):
        def f(k, a):
            return {
                "nextCursor": "old" if a["cursor"] is None else None,
                "taskFullInfo": task(
                    messagesCount=2, messages=[{"id": 2 if a["cursor"] is None else 1}]
                ),
            }

        self.assertEqual([m["id"] for m in get_task(f, T, P, B)["messages"]], [1, 2])

    def test_task_data_real_shape_messages_inside_task_full_info(self):
        """Реальная форма get_task_data: messages только в taskFullInfo.messages.

        Верхнеуровневые ключи — taskFullInfo/nextCursor/totalMessages; отдельного
        top-level messages нет (probe 16.12).
        """
        pid = "11111111-1111-4111-8111-111111111111"
        bid = "22222222-2222-4222-8222-222222222222"
        tid = "33333333-3333-4333-8333-333333333333"

        def f(k, a):
            self.assertEqual(k, "get_task_data")
            newer = a["cursor"] is None
            messages = (
                [
                    {"id": "m2", "text": "Задача 1: сообщение 2"},
                    {"id": "m3", "text": "Задача 1: сообщение 3"},
                ]
                if newer
                else [
                    {"id": "m0", "text": "Задача 1: сообщение 0"},
                    {"id": "m1", "text": "Задача 1: сообщение 1"},
                ]
            )
            return {
                "taskFullInfo": task(
                    id=tid,
                    projectId=pid,
                    boardId=bid,
                    title="Задача 1",
                    messagesCount=4,
                    messages=messages,
                ),
                "nextCursor": "older" if newer else None,
                "totalMessages": 4,
            }

        got = get_task(f, tid, pid, bid)
        self.assertEqual([m["id"] for m in got["messages"]], ["m0", "m1", "m2", "m3"])
        self.assertEqual(got["messagesCount"], 4)

    def test_chat_count_mismatch(self):
        with self.assertRaises(BackupError):
            get_task(
                lambda *a: {"nextCursor": None, "taskFullInfo": task(messagesCount=5)}, T, P, B
            )

    def test_scope_mismatch(self):
        with self.assertRaises(BackupError):
            get_task(
                lambda *a: {"nextCursor": None, "taskFullInfo": task(projectId="wrong")}, T, P, B
            )

    def test_page_chunks(self):
        def f(k, a):
            return {
                "nextCursor": "next" if a["cursor"] is None else None,
                "page": doc(content="abc" if a["cursor"] is None else "def"),
            }

        self.assertEqual(get_page(f, D, P, K)["content"], "abcdef")

    def test_page_single_chunk_no_cursor(self):
        """Реальная форма сервера: {page, structuredContent} без nextCursor.

        Живая проба 23.12.2026: kb_get_page не пагинируется, страница
        приходит одним куском; только пагинированная интерпретация давала
        invalid_response на всех 49 страницах.
        """

        def f(k, a):
            assert k == "kb_get_page" and a["cursor"] is None
            return {"page": doc(content="Целиком."), "structuredContent": {}}

        got = get_page(f, D, P, K)
        self.assertEqual(got["content"], "Целиком.")
        self.assertEqual(got["id"], D)

    def test_page_change(self):
        def f(k, a):
            return {
                "nextCursor": "next" if a["cursor"] is None else None,
                "page": doc(updatedAt=str(a["cursor"])),
            }

        with self.assertRaises(BackupError):
            get_page(f, D, P, K)

    def test_page_follows_top_level_and_nested_cursors(self):
        pid = "11111111-1111-4111-8111-111111111111"
        bid = "22222222-2222-4222-8222-222222222222"
        did = "44444444-4444-4444-8444-444444444444"
        seen = []

        def f(k, a):
            assert k == "kb_get_page" and a["id"] == did
            cursor = a["cursor"]
            seen.append(cursor)
            base = {
                "id": did,
                "projectId": pid,
                "boardId": bid,
                "updatedAt": "2026-12-23T06:00:00+03:00",
            }
            if cursor is None:
                return {
                    "nextCursor": "top-2",
                    "page": {**base, "content": "A", "nextCursor": "top-2"},
                }
            if cursor == "top-2":
                return {
                    "nextCursor": None,
                    "page": {**base, "content": "B", "nextCursor": "nested-3"},
                }
            assert cursor == "nested-3"
            return {
                "page": {**base, "content": "C", "nextCursor": None},
                "structuredContent": {},
            }

        got = get_page(f, did, pid, bid)
        self.assertEqual(got["content"], "ABC")
        self.assertIsNone(got["nextCursor"])
        self.assertEqual(seen, [None, "top-2", "nested-3"])

    def test_page_nested_cursor_change_detected(self):
        pid = "11111111-1111-4111-8111-111111111111"
        bid = "22222222-2222-4222-8222-222222222222"
        did = "44444444-4444-4444-8444-444444444444"

        def f(k, a):
            if a["cursor"] is None:
                return {
                    "nextCursor": None,
                    "page": {
                        "id": did,
                        "projectId": pid,
                        "boardId": bid,
                        "content": "A",
                        "updatedAt": "t1",
                        "nextCursor": "29978",
                    },
                }
            assert a["cursor"] == "29978"
            return {
                "nextCursor": None,
                "page": {
                    "id": did,
                    "projectId": pid,
                    "boardId": bid,
                    "content": "B",
                    "updatedAt": "t2",
                    "nextCursor": None,
                },
            }

        with self.assertRaises(BackupError):
            get_page(f, did, pid, bid)

    def test_page_conflicting_cursors_rejected(self):
        def f(k, a):
            return {
                "nextCursor": "top",
                "page": {**doc(content="A"), "nextCursor": "nested"},
            }

        with self.assertRaises(BackupError):
            get_page(f, D, P, K)

    def test_partial(self):
        class Bad(Fake):
            def __call__(self, k, a):
                if k == "get_task_data":
                    raise RuntimeError("secret not for report")
                return super().__call__(k, a)

        s = run(Bad())
        self.assertFalse(s["complete_for_requested_scope"])
        self.assertEqual(len(s["boards"][1]["pages"]), 1)
        self.assertNotIn("secret not for report", str(s))

    def test_group_scope_and_privacy(self):
        s = run(Fake())
        s["boards"][0]["tasks"][0]["assignedUsers"] = [
            {"email": "private@example.com", "name": "A"}
        ]
        v = group_copy(s, allowed_board_ids={B})
        self.assertEqual(len(v["boards"]), 1)
        self.assertNotIn("private@example.com", str(v))
        self.assertFalse(v["complete_for_requested_scope"])
        self.assertEqual(
            s["boards"][0]["tasks"][0]["assignedUsers"][0]["email"], "private@example.com"
        )

    def test_wrong_board(self):
        with self.assertRaises(BackupError):
            group_copy(run(Fake()), allowed_board_ids={"outside"})

    def test_atomic_file(self):
        import hashlib
        import stat

        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "archive.json"
            s = run(Fake())
            h = atomic_write(p, s)
            self.assertEqual(json.loads(p.read_bytes()), s)
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), h)
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)

    def test_stable(self):
        self.assertEqual(encode({"b": 1, "a": "ё"}), encode({"a": "ё", "b": 1}))


if __name__ == "__main__":
    unittest.main()
