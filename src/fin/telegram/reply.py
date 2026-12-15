"""Envio da resposta da conversa (texto, botões da proposta e gráfico), comum a texto e arquivo."""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable

from fin.chat import proposals
from fin.chat.service import ChatReply
from fin.telegram import details as details_store
from fin.telegram import view
from fin.telegram.client import TelegramError
from fin.telegram.delivery import split_text

log = logging.getLogger("fin.handlers")


def typing(client, chat_id: int) -> None:
    try:
        client.send_chat_action(chat_id, "typing")
    except TelegramError:
        pass  # só o "digitando..."; a resposta segue


def send_chart(client, chat_id: int, png: bytes | None, caption: str | None = None) -> None:
    """Gráfico opcional depois do texto; qualquer falha é ignorada (o texto já é a resposta)."""
    send = getattr(client, "send_photo", None)
    if png is None or send is None:
        return
    try:
        send(chat_id, png, caption) if caption else send(chat_id, png)
    except TelegramError as err:
        log.warning("envio do gráfico falhou (status=%s)", err.status)


def send_text(client, chat_id: int, text: str, buttons: list[list[tuple[str, str]]] | None = None,
              details: str | None = None) -> int | None:
    """Envia `text` (HTML do `view` ou texto puro) em partes que cabem no Telegram.

    Os botões vão na última parte; `details` guarda o resto e põe "Ver detalhes" no fim.
    Devolve o id da última mensagem."""
    parts = view.split_html(text) if isinstance(text, view.Html) else split_text(text)
    rows = list(buttons or [])
    if details:
        rows.append([(view.DETAILS_LABEL, details_store.put(details))])
    message_id = None
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        message_id = client.send_message(chat_id, part, rows if last and rows else None)
    return message_id


def send_card(client, chat_id: int, card) -> int | None:
    """Uma resposta de comando: texto, botão de detalhes e gráfico (com legenda curta)."""
    message_id = send_text(client, chat_id, card.text, card.buttons, card.details)
    send_chart(client, chat_id, card.chart, card.caption)
    return message_id


def show_details(client, chat_id: int, data: str) -> str:
    """Botão `dt:<código>`: manda os detalhes guardados. Devolve o aviso curto do toque."""
    text = details_store.get(data)
    if text is None:
        return "Os detalhes expiraram. Peça de novo."
    send_text(client, chat_id, view.Html(text))
    return "Detalhes abaixo."


def send_reply(conn: sqlite3.Connection, client, chat_id: int, reply: ChatReply,
               commit: Callable[[], None]) -> None:
    """Resposta da conversa: texto limpo, resto/premissas em "Ver detalhes"; Salvar/Cancelar
    ficam na última parte quando há proposta."""
    main = reply.main if reply.main is not None else reply.text
    body = main if isinstance(main, view.Html) else view.from_ai(main)
    head, rest = view.fold(body)
    pieces = [x for x in (rest, view.plain(reply.details) if reply.details else None) if x]
    buttons = None
    if reply.proposal_id is not None:
        buttons = [[("Salvar ✅", f"pr:ok:{reply.proposal_id}"),
                    ("Cancelar", f"pr:no:{reply.proposal_id}")]]
    message_id = send_text(client, chat_id, head, buttons,
                           view.Html("\n\n".join(pieces)) if pieces else None)
    if reply.proposal_id is not None and message_id is not None:
        proposals.set_message_id(conn, reply.proposal_id, message_id)
        commit()
    send_chart(client, chat_id, reply.chart, reply.caption)
