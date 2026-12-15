"""Cliente HTTP fino da Telegram Bot API (long polling, sem webhook)."""
from __future__ import annotations

from typing import Any

import httpx

from fin.telegram import view

BASE_URL = "https://api.telegram.org"
ALLOWED_UPDATES = ["message", "callback_query"]


class TelegramError(Exception):
    """Erro da API do Telegram. A mensagem nunca traz URL nem token."""

    def __init__(
        self,
        method: str,
        status: int | None = None,
        description: str | None = None,
        retry_after: int | None = None,
    ):
        self.method = method
        self.status = status
        self.description = description
        self.retry_after = retry_after
        super().__init__(f"Telegram {method}: status={status} {description}")


class TelegramClient:
    def __init__(self, token: str, *, http: httpx.Client | None = None):
        self._token = token
        self._http = http or httpx.Client(timeout=30)

    def __repr__(self) -> str:
        return "TelegramClient(token='***')"

    def _call(self, method: str, payload: dict[str, Any], timeout: float = 30,
              files: dict[str, Any] | None = None) -> Any:
        url = f"{BASE_URL}/bot{self._token}/{method}"
        resp = None
        failed = False
        try:
            resp = (self._http.post(url, data=payload, files=files, timeout=timeout) if files
                    else self._http.post(url, json=payload, timeout=timeout))
        except httpx.HTTPError:
            failed = True
        # raise fora do except: a exceção do httpx (com a URL/token) não fica em __context__
        if failed or resp is None:
            raise TelegramError(method, None, "sem resposta")
        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}
        if resp.status_code >= 400 or body.get("ok") is not True:
            desc = body.get("description")
            params = body.get("parameters")
            retry = params.get("retry_after") if isinstance(params, dict) else None
            raise TelegramError(
                method,
                resp.status_code,
                desc if isinstance(desc, str) else None,
                retry if isinstance(retry, int) else None,
            )
        return body.get("result")

    def download_file(self, file_id: str, max_bytes: int) -> bytes:
        """Baixa um arquivo recebido (áudio). A URL de download leva o token: o erro não a mostra."""
        info = self._call("getFile", {"file_id": file_id})
        path = info.get("file_path") if isinstance(info, dict) else None
        if not isinstance(path, str):
            raise TelegramError("getFile", None, "sem caminho do arquivo")
        resp = None
        try:
            resp = self._http.get(f"{BASE_URL}/file/bot{self._token}/{path}", timeout=60)
        except httpx.HTTPError:
            pass
        if resp is None or resp.status_code != 200:
            raise TelegramError("downloadFile", None if resp is None else resp.status_code,
                                "download falhou")
        if len(resp.content) > max_bytes:
            raise TelegramError("downloadFile", 413, "arquivo grande demais")
        return resp.content

    def get_updates(self, offset: int | None, timeout: int = 25) -> list[dict]:
        payload: dict[str, Any] = {"timeout": timeout, "allowed_updates": ALLOWED_UPDATES}
        if offset is not None:
            payload["offset"] = offset
        return self._call("getUpdates", payload, timeout=timeout + 10)

    def send_message(
        self, chat_id: int, text: str, buttons: list[list[tuple[str, str]]] | None = None
    ) -> int:
        """Texto puro, ou HTML do Telegram quando `text` é um `view.Html`.

        Se o Telegram recusar a formatação (400 "can't parse entities"), reenvia o mesmo texto
        sem as tags: a resposta nunca se perde por causa de uma tag."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "link_preview_options": {"is_disabled": True},
        }
        if buttons:
            payload["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": t, "callback_data": d} for t, d in row] for row in buttons
                ]
            }
        if isinstance(text, view.Html):
            try:
                return self._call("sendMessage", {**payload, "text": str(text),
                                                  "parse_mode": "HTML"})["message_id"]
            except TelegramError as err:
                if err.status != 400 or "parse" not in (err.description or "").lower():
                    raise
                payload["text"] = view.strip_tags(text)
        return self._call("sendMessage", payload)["message_id"]

    def send_photo(self, chat_id: int, png: bytes, caption: str | None = None) -> int:
        """Envia um PNG (multipart). Texto puro na legenda."""
        payload: dict[str, Any] = {"chat_id": str(chat_id)}
        if caption:
            payload["caption"] = caption[:1000]
        return self._call("sendPhoto", payload, timeout=60,
                          files={"photo": ("grafico.png", png, "image/png")})["message_id"]

    def answer_callback(self, callback_id: str, text: str) -> None:
        self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        self._call("sendChatAction", {"chat_id": chat_id, "action": action})

    def edit_message_reply_markup(self, chat_id: int, message_id: int,
                                  buttons: list[list[tuple[str, str]]] | None = None) -> None:
        """Troca os botões de uma mensagem (sem `buttons`, tira todos)."""
        keyboard = [[{"text": t, "callback_data": d} for t, d in row] for row in buttons or []]
        self._call("editMessageReplyMarkup", {
            "chat_id": chat_id, "message_id": message_id,
            "reply_markup": {"inline_keyboard": keyboard}})

