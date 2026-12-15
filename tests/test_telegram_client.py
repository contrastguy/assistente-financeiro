import json

import httpx
import pytest
import respx

from fin.telegram.client import TelegramClient, TelegramError

BASE = "https://api.telegram.org"
TOKEN = "TOKEN123:abc"
URL = f"/bot{TOKEN}"


@pytest.fixture
def client():
    return TelegramClient(TOKEN)


@respx.mock(base_url=BASE)
def test_send_message_plain_text_with_buttons(respx_mock, client):
    route = respx_mock.post(f"{URL}/sendMessage").respond(
        json={"ok": True, "result": {"message_id": 42}}
    )
    got = client.send_message(7, "<b>x</b>", [[("Normal, não avisar mais", "sup:5")]])
    assert got == 42
    body = json.loads(route.calls.last.request.content)
    assert body["text"] == "<b>x</b>"
    assert "parse_mode" not in body
    assert body["chat_id"] == 7
    assert body["link_preview_options"] == {"is_disabled": True}
    assert body["reply_markup"] == {
        "inline_keyboard": [[{"text": "Normal, não avisar mais", "callback_data": "sup:5"}]]
    }


@respx.mock(base_url=BASE)
def test_get_updates_passes_offset_and_allowed_updates(respx_mock, client):
    route = respx_mock.post(f"{URL}/getUpdates").respond(
        json={"ok": True, "result": [{"update_id": 10}]}
    )
    assert client.get_updates(10) == [{"update_id": 10}]
    body = json.loads(route.calls.last.request.content)
    assert body["offset"] == 10
    assert body["timeout"] == 25
    assert body["allowed_updates"] == ["message", "callback_query"]


@respx.mock(base_url=BASE)
def test_answer_callback(respx_mock, client):
    route = respx_mock.post(f"{URL}/answerCallbackQuery").respond(json={"ok": True, "result": True})
    assert client.answer_callback("cb1", "ok") is None
    body = json.loads(route.calls.last.request.content)
    assert body == {"callback_query_id": "cb1", "text": "ok"}


@respx.mock(base_url=BASE)
def test_error_never_contains_token(respx_mock, client):
    respx_mock.post(f"{URL}/sendMessage").respond(
        401, json={"ok": False, "description": "Unauthorized"}
    )
    with pytest.raises(TelegramError) as ei:
        client.send_message(1, "x")
    assert "TOKEN123:abc" not in str(ei.value)
    assert "Unauthorized" in str(ei.value)
    assert ei.value.status == 401

    respx_mock.post(f"{URL}/sendMessage").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(TelegramError) as ei:
        client.send_message(1, "x")
    assert "TOKEN123:abc" not in str(ei.value)
    assert "TOKEN123:abc" not in repr(ei.value)
    assert ei.value.status is None
    assert ei.value.__cause__ is None and ei.value.__context__ is None


@respx.mock(base_url=BASE)
def test_ok_false_with_http_200_raises(respx_mock, client):
    respx_mock.post(f"{URL}/sendMessage").respond(json={"ok": False, "description": "Bad"})
    with pytest.raises(TelegramError, match="Bad"):
        client.send_message(1, "x")


@respx.mock(base_url=BASE)
def test_429_exposes_retry_after(respx_mock, client):
    respx_mock.post(f"{URL}/sendMessage").respond(
        429, json={"ok": False, "parameters": {"retry_after": 7}}
    )
    with pytest.raises(TelegramError) as ei:
        client.send_message(1, "x")
    assert ei.value.retry_after == 7


def test_repr_hides_token(client):
    assert "TOKEN123" not in repr(client)


# --- E2 Task 6 ---

def test_send_chat_action_and_remove_buttons():
    import json

    import httpx
    import respx

    from fin.telegram.client import TelegramClient
    with respx.mock(base_url="https://api.telegram.org") as mock:
        a = mock.post("/botTOKEN123:abc/sendChatAction").mock(
            return_value=httpx.Response(200, json={"ok": True, "result": True}))
        e = mock.post("/botTOKEN123:abc/editMessageReplyMarkup").mock(
            return_value=httpx.Response(200, json={"ok": True, "result": True}))
        c = TelegramClient("TOKEN123:abc")
        c.send_chat_action(7, "typing")
        c.edit_message_reply_markup(7, 9)
        assert json.loads(a.calls[0].request.content) == {"chat_id": 7, "action": "typing"}
        assert json.loads(e.calls[0].request.content) == {
            "chat_id": 7, "message_id": 9, "reply_markup": {"inline_keyboard": []}}


@respx.mock(base_url=BASE)
def test_send_photo_is_multipart_with_png_and_caption(respx_mock, client):
    route = respx_mock.post(f"{URL}/sendPhoto").respond(json={"ok": True, "result": {"message_id": 5}})
    assert client.send_photo(7, b"\x89PNGdata", "legenda") == 5
    req = route.calls.last.request
    assert req.headers["content-type"].startswith("multipart/form-data")
    body = req.content
    assert b'name="chat_id"' in body and b"\r\n7\r\n" in body and b"legenda" in body
    assert b'filename="grafico.png"' in body and b"image/png" in body and b"\x89PNGdata" in body


@respx.mock(base_url=BASE)
def test_send_photo_error_has_no_token(respx_mock, client):
    respx_mock.post(f"{URL}/sendPhoto").respond(status_code=400, json={"ok": False, "description": "bad"})
    with pytest.raises(TelegramError) as err:
        client.send_photo(7, b"x")
    assert TOKEN not in str(err.value)


@respx.mock(base_url=BASE)
def test_html_message_uses_parse_mode_html(respx_mock, client):
    from fin.telegram.view import Html
    route = respx_mock.post(f"{URL}/sendMessage").respond(json={"ok": True, "result": {"message_id": 1}})
    client.send_message(7, Html("<b>oi</b>"))
    assert json.loads(route.calls.last.request.content)["parse_mode"] == "HTML"


@respx.mock(base_url=BASE)
def test_html_rejected_by_telegram_is_resent_as_plain_text(respx_mock, client):
    from fin.telegram.view import Html
    route = respx_mock.post(f"{URL}/sendMessage").mock(side_effect=[
        httpx.Response(400, json={"ok": False, "error_code": 400,
                                  "description": "Bad Request: can't parse entities: x"}),
        httpx.Response(200, json={"ok": True, "result": {"message_id": 5}}),
    ])
    assert client.send_message(7, Html("<b>oi &lt; você</b>")) == 5
    last = json.loads(route.calls.last.request.content)
    assert last["text"] == "oi < você" and "parse_mode" not in last
