"""Envio da resposta da conversa (texto, botões da proposta e gráfico), comum a texto e arquivo."""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable

from fin.chat import proposals
from fin.chat.service import ChatReply
from fin.telegram.client import TelegramError
from fin.telegram.delivery import split_text

log = logging.getLogger("fin.handlers")


def typing(client, chat_id: int) -> None:
    try:
        client.send_chat_action(chat_id, "typing")
    except TelegramError:
        pass  # só o "digitando..."; a resposta segue


def send_chart(client, chat_id: int, png: bytes | None) -> None:
    """Gráfico opcional depois do texto; qualquer falha é ignorada (o texto já é a resposta)."""
    send = getattr(client, "send_photo", None)
    if png is None or send is None:
        return
    try:
        send(chat_id, png)
    except TelegramError as err:
        log.warning("envio do gráfico falhou (status=%s)", err.status)


def send_reply(conn: sqlite3.Connection, client, chat_id: int, reply: ChatReply,
               commit: Callable[[], None]) -> None:
    """Se há proposta, os botões Salvar/Cancelar vão na última parte."""
    parts = split_text(reply.text)
    message_id = None
    for i, part in enumerate(parts):
        buttons = None
        if reply.proposal_id is not None and i == len(parts) - 1:
            buttons = [[("Salvar ✅", f"pr:ok:{reply.proposal_id}"),
                        ("Cancelar", f"pr:no:{reply.proposal_id}")]]
        message_id = client.send_message(chat_id, part, buttons)
    if reply.proposal_id is not None and message_id is not None:
        proposals.set_message_id(conn, reply.proposal_id, message_id)
        commit()
    send_chart(client, chat_id, reply.chart)
