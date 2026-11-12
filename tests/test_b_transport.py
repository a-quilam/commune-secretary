"""Группа B: транспорт Telegram (BotApi/normalize/rich/poller/registration) и хранение.

Без сети: настоящий http-слой BotApi проверяется через httpx.MockTransport,
для остального используется FakeApi (эталон контракта).
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
import pytest

from commune_secretary.config import Settings
from commune_secretary.domain import Member, SessionState
from commune_secretary.storage import Repo, connect
from commune_secretary.tg.api import BotApi, TelegramError
from commune_secretary.tg.normalize import message_to_source, parse_update
from commune_secretary.tg.poller import Poller
from commune_secretary.tg.rich_adapter import parse_rich_blocks, publish
from tests.fake_env import (
    FakeApi,
    make_document_message,
    make_edited_message,
    make_message,
    make_rich_message,
    mk_member,
)

BOT_ID = 777000
CHAT = -1002000
THREAD = 55
AT = datetime(2026, 1, 7, 12, 0, tzinfo=UTC)


def _settings(chat_id: int = CHAT) -> Settings:
    return Settings.from_env(
        env={"SECRETARY_TARGET_CHAT_ID": str(chat_id), "SECRETARY_TARGET_THREAD_ID": str(THREAD)}
    )


@asynccontextmanager
async def _bot(handler):
    """BotApi на MockTransport с гарантированным закрытием клиента."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        yield BotApi("TESTTOKEN", http=client)
    finally:
        await client.aclose()


# ==== normalize ====


async def test_text_message_to_source():
    upd = make_message("Протокол от 6 января", message_id=101)
    kind, msg = parse_update(upd)
    assert kind == "message"
    sm = message_to_source(msg, BOT_ID)
    assert sm.chat_id == CHAT
    assert sm.message_id == 101
    assert sm.thread_id == THREAD
    assert sm.user_id == 5001
    assert sm.user_name == "Ян"
    assert sm.is_bot is False
    assert sm.kind == "text"
    assert sm.text == "Протокол от 6 января"
    assert sm.edited is False
    assert sm.edit_date is None
    assert sm.date.tzinfo is not None
    assert sm.date == datetime(2026, 1, 6, 20, 40, tzinfo=UTC)
    assert len(sm.blocks) == 1
    assert sm.blocks[0].text == "Протокол от 6 января"
    assert sm.blocks[0].kind == "text"
    assert "101" in sm.raw_json


async def test_formatted_text_entities_saved():
    upd = make_message("Жирный и курсив", message_id=102)
    upd["message"]["entities"] = [
        {"type": "bold", "offset": 0, "length": 6},
        {"type": "italic", "offset": 10, "length": 7},
    ]
    sm = message_to_source(upd["message"], BOT_ID)
    assert sm.kind == "text"
    ents = json.loads(sm.blocks[0].entities_json)
    assert ents[0]["type"] == "bold"
    assert ents[1]["type"] == "italic"
    assert len(ents) == 2


async def test_rich_message_blocks_in_order():
    upd = make_rich_message(["Шапка", "1. Вопрос один", "2. Вопрос два"], message_id=110)
    kind, msg = parse_update(upd)
    assert kind == "message"
    sm = message_to_source(msg, BOT_ID)
    assert sm.kind == "rich"
    blocks = parse_rich_blocks(msg)
    assert [b.text for b in blocks] == ["Шапка", "1. Вопрос один", "2. Вопрос два"]
    assert [b.kind for b in blocks] == ["paragraph", "paragraph", "paragraph"]
    assert "rich_message" in sm.raw_json


async def test_document_message():
    upd = make_document_message(name="протокол.txt", content="Протокол", caption="Свежий протокол")
    kind, msg = parse_update(upd)
    assert kind == "message"
    sm = message_to_source(msg, BOT_ID)
    assert sm.kind == "document"
    assert sm.doc_name == "протокол.txt"
    assert sm.doc_text is None  # файл качает вызывающий
    assert sm.text == "Свежий протокол"
    assert "document" not in sm.raw_json


async def test_multiple_messages_distinct_ids():
    msgs = [make_message(f"msg {i}", message_id=200 + i) for i in range(3)]
    sources = [message_to_source(parse_update(u)[1], BOT_ID) for u in msgs]
    assert len(sources) == 3
    ids = [s.message_id for s in sources]
    assert len(set(ids)) == 3
    assert all(s.kind == "text" for s in sources)


async def test_message_without_thread():
    upd = make_message("личное", message_id=300, thread_id=None)
    sm = message_to_source(upd["message"], BOT_ID)
    assert sm.thread_id is None


async def test_edited_message_parse_and_edit_date():
    base = make_message("старый текст", message_id=400)
    upd = make_edited_message(base, "новый текст")
    kind, msg = parse_update(upd)
    assert kind == "edited_message"
    sm = message_to_source(msg, BOT_ID)
    assert sm.text == "новый текст"
    assert sm.edited is False  # флаг ставит вызывающий по типу update
    assert sm.edit_date is not None
    assert sm.edit_date == datetime(2026, 1, 6, 20, 55, tzinfo=UTC)


async def test_user_without_username():
    upd = make_message("привет", message_id=401, username=None)
    assert "username" not in upd["message"]["from"]
    sm = message_to_source(upd["message"], BOT_ID)
    assert sm.user_name == "Ян"


# ==== BotApi (MockTransport) ====


async def test_botapi_error_code_420():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "error_code": 420, "description": "Flood"})

    async with _bot(handler) as api:
        with pytest.raises(TelegramError) as ei:
            await api.send_message(CHAT, "текст")
    assert ei.value.status == 420
    assert ei.value.description == "Flood"


async def test_botapi_http_500():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Internal Server Error")

    async with _bot(handler) as api:
        with pytest.raises(TelegramError) as ei:
            await api.call("sendMessage", {"chat_id": CHAT, "text": "x"})
    assert ei.value.status == 500


async def test_botapi_network_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    async with _bot(handler) as api:
        with pytest.raises(TelegramError) as ei:
            await api.get_me()
    assert ei.value.status == 0
    assert "boom" in ei.value.description


async def test_botapi_send_message_and_get_updates_payloads():
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = str(request.url)
        body = json.loads(request.content)
        seen.append((path.split("/botTESTTOKEN/")[1], body))
        if path.endswith("/sendMessage"):
            assert body["chat_id"] == CHAT
            assert body["text"] == "привет"
            assert body["message_thread_id"] == THREAD
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})
        return httpx.Response(
            200,
            json={"ok": True, "result": [{"update_id": 5, "message": {"message_id": 1}}]},
        )

    async with _bot(handler) as api:
        sent = await api.send_message(CHAT, "привет", message_thread_id=THREAD)
        updates = await api.get_updates(6, timeout=50, allowed_updates=["message"])
    assert sent["message_id"] == 77
    assert updates[0]["update_id"] == 5
    method, body = seen[1]
    assert method == "getUpdates"
    assert body == {"offset": 6, "timeout": 50, "allowed_updates": ["message"]}


async def test_botapi_send_document_multipart():
    def handler(request: httpx.Request) -> httpx.Response:
        assert "sendDocument" in str(request.url)
        assert "multipart/form-data" in request.headers["content-type"]
        content = request.content
        assert b'name="document"' in content
        assert b"protocol_test.txt" in content
        assert b'name="chat_id"' in content
        assert str(CHAT).encode() in content
        assert b'name="caption"' in content
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {"message_id": 88, "document": {"file_name": "protocol_test.txt"}},
            },
        )

    async with _bot(handler) as api:
        res = await api.send_document(CHAT, b"data", "protocol_test.txt", caption="подпись")
    assert res["message_id"] == 88
    assert res["document"]["file_name"] == "protocol_test.txt"


# ==== poller ====


async def test_poller_offset_dedup():
    updates = [
        {"update_id": 101, "message": {"message_id": 1, "text": "a"}},
        {"update_id": 202, "message": {"message_id": 2, "text": "b"}},
    ]
    offsets: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        # серверная имитация: всегда отдаёт ОДИН И ТОТ ЖЕ список
        return httpx.Response(200, json={"ok": True, "result": updates})

    processed: list[int] = []
    store = [0]

    async def on_update(update: dict) -> None:
        processed.append(update["update_id"])

    def offset_save(v: int) -> None:
        offsets.append(v)
        store[0] = v

    async with _bot(handler) as api:
        poller = Poller(api, on_update, lambda: store[0], offset_save)
        assert await poller.poll_once() == 2
        assert processed == [101, 202]
        assert store[0] == 203
        # тот же список, но offset=203 — дубликат не обрабатывается второй раз
        assert await poller.poll_once() == 0
    assert processed == [101, 202]
    assert offsets == [203]


async def test_poller_survives_network_error():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("offline")
        return httpx.Response(
            200, json={"ok": True, "result": [{"update_id": 7, "message": {"message_id": 1}}]}
        )

    processed: list[int] = []
    store = [0]
    stop = asyncio.Event()

    async def on_update(update: dict) -> None:
        processed.append(update["update_id"])
        stop.set()

    async with _bot(handler) as api:
        poller = Poller(
            api, on_update, lambda: store[0], lambda v: store.__setitem__(0, v), stop=stop
        )
        poller.pause = 0  # тест без реальных таймингов
        await asyncio.wait_for(poller.run_forever(), timeout=5)
    assert processed == [7]
    assert store[0] == 8
    assert calls["n"] == 2
    assert poller.last_error is not None and "offline" in poller.last_error


# ==== регистрация ====


async def _register(
    repo: Repo, api, uid: int, first: str = "", last: str = "", username: str = ""
) -> Member:
    tg_user: dict = {"id": uid}
    if first:
        tg_user["first_name"] = first
    if last:
        tg_user["last_name"] = last
    if username:
        tg_user["username"] = username
    from commune_secretary.tg.registration import ensure_member

    return await ensure_member(repo, api, _settings(), tg_user, AT)


async def test_registration_ensure_member():
    repo = Repo(connect(":memory:"))
    api = FakeApi()
    m = await _register(repo, api, 5100, first="Ольга", last="Иванова", username="olga")
    assert m.display_name == "Ольга Иванова"
    assert m.username == "olga"
    assert m.name_variants == ["Ольга", "Иванова", "olga"]
    assert m.is_group_member is True  # заглушка FakeApi отвечает status=member
    assert m.can_dm is False  # DM-флаг выставит вызывающий через repo.set_member_dm_ok
    assert m.registered_at == AT
    assert repo.get_member(5100) is not None


async def test_registration_group_check_failure():
    class FailingGroupApi(FakeApi):
        async def get_chat_member(self, chat_id: int, user_id: int) -> dict:
            raise TelegramError(400, "user not found")

    repo = Repo(connect(":memory:"))
    api = FailingGroupApi()
    m = await _register(repo, api, 5101, first="Пётр")
    assert m.display_name == "Пётр"
    assert m.username is None
    assert m.is_group_member is False  # ошибка проверки не мешает регистрации
    assert repo.get_member(5101) is not None


# ==== хранение ====


async def test_sqlite_restart_preserves_data(tmp_path):
    path = tmp_path / "restart.db"
    conn = connect(path)
    repo = Repo(conn)
    repo.upsert_member(mk_member(5200, "Вера", "vera"), AT)
    sess = repo.create_session(
        datetime(2026, 1, 6, 22, 0, tzinfo=UTC),
        datetime(2026, 1, 13, 21, 30, tzinfo=UTC),
        SessionState.COLLECTING,
        AT,
    )
    repo.claim_update(900)
    conn.close()

    conn2 = connect(path)
    repo2 = Repo(conn2)
    m = repo2.get_member(5200)
    assert m is not None and m.display_name == "Вера" and m.username == "vera"
    s = repo2.get_session(sess.id)
    assert s is not None and s.state == SessionState.COLLECTING
    assert repo2.claim_update(900) is False  # идемпотентность пережила перезапуск
    conn2.close()


# ==== rich publish ====


async def test_publish_rich_falls_back_to_document():
    """Документ всегда уходит файлом; rich для документа не применяется."""
    api = FakeApi()  # sendRichMessage у FakeApi -> TelegramError 404 (защитный путь)
    res = await publish(api, CHAT, THREAD, "Протокол:\n1. Вопрос", b"doc-bytes", "on")
    assert res.sent_method == "sendDocument"
    assert res.fell_back is False, "документ идёт файлом по плану, это не откат"
    assert res.message_id > 0
    call = api.last(CHAT, "sendDocument")
    assert call is not None
    assert call.payload["filename"].startswith("protocol_")
    assert call.payload["caption"].startswith("Протокол")
    assert call.payload["message_thread_id"] == THREAD


async def test_publish_rich_fallback_on_404():
    """Rich-метод недоступен (404) -> в auto откат на sendMessage с журналированием.

    (FakeApi теперь поддерживает sendRichMessage: ломаем его через fail();
    в режиме "on" вместо отката кидается RichPublishError — см. test_d.)
    """
    api = FakeApi()
    api.fail("sendRichMessage", TelegramError(404, "Not Found: method not found"))
    res = await publish(api, CHAT, THREAD, "Протокол:\n1. Вопрос", None, "auto")
    assert res.sent_method == "sendMessage"
    assert res.fell_back is True
    assert "404" in res.note or "Not Found" in res.note
    call = api.last(CHAT, "sendMessage")
    assert call is not None
    assert "1. Вопрос" in call.payload["text"], "при откате текст доставлен целиком"


async def test_publish_rich_success():
    class RichOkApi(FakeApi):
        async def send_rich_message(self, chat_id, rich_message, message_thread_id=None, **extra):
            blocks = rich_message.get("blocks", [])
            # ВЕСЬ текст уходит блоками (не только первая строка)
            assert blocks == [
                {"type": "paragraph", "text": "Протокол:"},
                {"type": "paragraph", "text": "1. Вопрос"},
            ]
            return {"message_id": 321}

    api = RichOkApi()
    res = await publish(api, CHAT, THREAD, "Протокол:\n1. Вопрос", None, "auto")
    assert res.sent_method == "sendRichMessage"
    assert res.fell_back is False
    assert res.message_id == 321


async def test_publish_rich_does_not_lose_long_text():
    """P0-регресс: длинный НЕ-протокольный текст (is_final_protocol=False)
    уходит файлом, rich не применяется."""
    long_text = "\n".join(
        f"Пункт {i}. текст вопроса с подробным описанием состояния" for i in range(1, 80)
    )
    assert len(long_text) > 4096, "тест должен использовать длинный текст"

    class RichOkApi(FakeApi):
        async def send_rich_message(self, chat_id, rich_message, message_thread_id=None, **extra):
            blocks = rich_message.get("blocks", [])
            joined = "\n".join(b["text"] for b in blocks)
            assert "Пункт 59" in joined, "rich получил не весь текст"
            raise AssertionError("rich не должен применяться к длинному не-протокольному тексту")

    api = RichOkApi()
    res = await publish(api, CHAT, THREAD, long_text, None, "on")
    # длинный текст уходит файлом, а не rich-блоками
    assert res.sent_method == "sendDocument"
    call = api.last(CHAT, "sendDocument")
    assert call is not None


async def test_publish_rich_short_text_no_first_line_loss():
    """Даже короткий rich-успех содержит все строки, а не заголовок."""
    text = "Напоминание\nПришлите протокол собрания в чат"

    class RichOkApi(FakeApi):
        async def send_rich_message(self, chat_id, rich_message, message_thread_id=None, **extra):
            blocks = rich_message.get("blocks", [])
            joined = "\n".join(b["text"] for b in blocks)
            assert "Пришлите протокол" in joined

    api = RichOkApi()
    res = await publish(api, CHAT, THREAD, text, None, "on")
    assert res.sent_method == "sendRichMessage"


async def test_publish_off_plain_message():
    api = FakeApi()
    res = await publish(api, CHAT, THREAD, "короткий протокол", None, "off")
    assert res.sent_method == "sendMessage"
    assert res.fell_back is False  # это не откат: rich отключён настройкой
    assert res.note != ""
    call = api.last(CHAT, "sendMessage")
    assert call.payload["text"] == "короткий протокол"
    assert call.payload["message_thread_id"] == THREAD
