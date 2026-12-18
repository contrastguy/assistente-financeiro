"""Documento e foto recebidos no Telegram.

O arquivo fica só em memória: não vai para o disco, para o banco nem para o log. OFX nunca é
gravado direto: o código mostra o resumo e só importa no botão; o que está pendente também fica
só em memória (reiniciou o bot ou passou 1 hora, é preciso mandar de novo). O resto vira anexo da
conversa livre (`chat.service`), onde é mascarado, cortado e tratado como dado não confiável.
"""
from __future__ import annotations

import logging
import secrets
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from fin import files, queries
from fin.chat import service as chat_service
from fin.chat.mask import clean_description
from fin.fmt import br_date, format_brl
from fin.ofx_import import Statement, import_statement, parse_statement, preview
from fin.telegram.client import TelegramError
from fin.telegram.reply import send_reply, typing

log = logging.getLogger("fin.handlers")

PENDING_TTL = timedelta(hours=1)
MAX_PENDING = 5
MAX_ACCOUNT_BUTTONS = 12
GONE = "Esse arquivo não está mais na memória: mande o OFX de novo."


@dataclass
class Pending:
    statement: Statement
    created: datetime
    account_id: int | None = None


PENDING: dict[str, Pending] = {}


def message(conn: sqlite3.Connection, client, chat_id: int, ai, msg: dict, today: date,
            now_utc: datetime, commit: Callable[[], None], passwords: Sequence[str],
            without_ai: str) -> None:
    """Trata `document` ou `photo`; a legenda é a pergunta."""
    document = msg.get("document")
    if document is not None:
        media = document
        name = document.get("file_name") or "arquivo"
        mime = document.get("mime_type") or ""
    elif msg.get("photo"):
        media = max(msg["photo"], key=lambda p: (p.get("width") or 0) * (p.get("height") or 0))
        name, mime = "foto.jpg", "image/jpeg"
    else:  # vídeo
        client.send_message(chat_id, files.ACCEPTED)
        return
    caption = (msg.get("caption") or "").strip()
    if (media.get("file_size") or 0) > files.MAX_FILE_BYTES:
        client.send_message(chat_id, "Arquivo grande demais: o Telegram só me deixa baixar até "
                                     "20 MB.")
        return
    typing(client, chat_id)
    try:
        data = client.download_file(media["file_id"], files.MAX_FILE_BYTES)
    except TelegramError as err:
        log.warning("download de arquivo falhou (status=%s)", err.status)
        client.send_message(chat_id, "Não consegui baixar o arquivo. Pode mandar de novo?")
        return
    kind = files.detect(name, mime, data)
    if kind is None:
        client.send_message(chat_id, "Não consigo ler esse tipo de arquivo. " + files.ACCEPTED)
        return
    if kind == "ofx":
        _ofx(conn, client, chat_id, ai, data, name, caption, today, now_utc, commit)
        return
    if ai is None:
        client.send_message(chat_id, without_ai)
        return
    try:
        content = files.extract(kind, data, passwords)
    except files.FileError as err:
        client.send_message(chat_id, str(err))
        return
    attachment = chat_service.Attachment(name, content.text, content.images, content.notes)
    _converse(conn, client, chat_id, ai, caption, attachment, today, now_utc, commit)


def _converse(conn, client, chat_id: int, ai, caption: str, attachment, today: date,
              now_utc: datetime, commit: Callable[[], None]) -> None:
    typing(client, chat_id)
    reply = chat_service.answer(conn, ai, caption, today, now_utc, commit, attachment=attachment)
    send_reply(conn, client, chat_id, reply, commit)


# --- OFX ---

def _accounts(conn: sqlite3.Connection, statement: Statement) -> tuple[dict[int, str], int | None]:
    """(contas oferecidas, conta reconhecida pelo final do ACCTID)."""
    labels = queries.account_labels(conn)
    info = {r["id"]: r for r in conn.execute("SELECT id, type, number_tail FROM accounts")}
    wanted = "CREDIT" if statement.card else "BANK"
    same_type = {i: label for i, label in labels.items() if info[i]["type"] == wanted}
    tail = "".join(ch for ch in statement.acct_id or "" if ch.isdigit())[-4:]
    hits = [i for i in same_type if len(tail) == 4 and info[i]["number_tail"] == tail]
    return same_type or labels, hits[0] if len(hits) == 1 else None


def _ofx(conn, client, chat_id: int, ai, data: bytes, name: str, caption: str, today: date,
         now_utc: datetime, commit: Callable[[], None]) -> None:
    try:
        statement = parse_statement(data)
    except ValueError as err:
        reason = ("ele traz mais de um extrato; exporte uma conta por arquivo"
                  if "mais de um extrato" in str(err) else "arquivo inválido ou ilegível")
        client.send_message(chat_id, f"Não consegui ler esse OFX: {reason}.")
        return
    if not statement.txs:
        client.send_message(chat_id, "Esse OFX não tem nenhum lançamento.")
        return
    offered, account_id = _accounts(conn, statement)
    if not offered:
        client.send_message(chat_id, "Ainda não há conta para receber esse OFX. Rode a coleta ou "
                                     "importe pelo PC (fin import).")
        return
    _drop_old(now_utc)
    while len(PENDING) >= MAX_PENDING:
        PENDING.pop(next(iter(PENDING)))
    token = secrets.token_hex(4)
    PENDING[token] = Pending(statement, now_utc, account_id)
    if account_id is None:
        buttons = [[(label[:60], f"fx:acc:{token}:{i}")]
                   for i, label in list(offered.items())[:MAX_ACCOUNT_BUTTONS]]
        buttons.append([("Cancelar", f"fx:no:{token}")])
        client.send_message(chat_id, "OFX recebido, mas não reconheci a conta.\n"
                            f"{_period(statement)}\nNada foi gravado. De qual conta é?", buttons)
    else:
        _send_summary(conn, client, chat_id, token, offered[account_id])
    if caption and ai is not None:
        _converse(conn, client, chat_id, ai, caption, _ofx_attachment(name, statement), today,
                  now_utc, commit)


def _drop_old(now_utc: datetime) -> None:
    for token in [t for t, p in PENDING.items() if now_utc - p.created > PENDING_TTL]:
        del PENDING[token]


def _period(statement: Statement) -> str:
    days = sorted(t[1] for t in statement.txs)
    income = sum(t[2] for t in statement.txs if t[2] > 0)
    spent = -sum(t[2] for t in statement.txs if t[2] < 0)
    return (f"Período: {br_date(days[0])} a {br_date(days[-1])}\n"
            f"Lançamentos: {len(days)} (entradas {format_brl(income)}; saídas {format_brl(spent)})")


def _send_summary(conn, client, chat_id: int, token: str, label: str) -> None:
    pending = PENDING[token]
    statement = pending.statement
    report = preview(conn, statement, pending.account_id)
    known = report.skipped + report.duplicates
    new = report.inserted - report.duplicates
    lines = [f"OFX recebido: {'fatura de cartão' if statement.card else 'extrato de conta'}",
             f"Conta: {label}", _period(statement), f"Já existem: {known} · Novos: {new}"]
    biggest = sorted((t for t in statement.txs if t[2] < 0), key=lambda t: t[2])[:3]
    if biggest:
        lines.append("Maiores saídas: " + "; ".join(
            f"{format_brl(-t[2])} {clean_description(t[3], 30)}" for t in biggest))
    if report.balance_note:
        lines.append(f"Saldo: {report.balance_note} (ao importar).")
    lines.append("Nada foi gravado ainda.")
    client.send_message(chat_id, "\n".join(lines),
                        [[("Importar", f"fx:ok:{token}"), ("Cancelar", f"fx:no:{token}")]])


def _ofx_attachment(name: str, statement: Statement) -> chat_service.Attachment:
    text = "\n".join(f"{day} | {format_brl(cents)} | {clean_description(desc)}"
                     for _fitid, day, cents, desc in statement.txs)
    return chat_service.Attachment(
        name, text, new_entries=False,
        notes=("extrato OFX; o bot já mostrou o resumo com botão para importar. Nada foi importado "
               "ainda e estes lançamentos não estão nos DADOS por causa deste arquivo",))


def callback(conn: sqlite3.Connection, client, chat_id: int, query: dict, now_utc: datetime,
             commit: Callable[[], None]) -> None:
    """Botões do OFX: fx:ok:<token>, fx:no:<token>, fx:acc:<token>:<conta>."""
    parts = (query.get("data") or "").split(":")
    action = parts[1] if len(parts) > 2 else ""
    token = parts[2] if len(parts) > 2 else ""
    _drop_old(now_utc)
    pending = PENDING.get(token)
    result = chosen = None
    keep_buttons = False
    if action == "no":
        PENDING.pop(token, None)
        reply = "Cancelado. Nada foi gravado."
    elif pending is None:
        reply = GONE
    elif action == "acc":
        offered, _ = _accounts(conn, pending.statement)
        wanted = parts[3] if len(parts) == 4 else ""
        chosen = next((i for i in offered if str(i) == wanted), None)
        if chosen is None:
            reply, keep_buttons = "Conta inválida.", True
        else:
            pending.account_id = chosen
            reply = offered[chosen]
    elif action == "ok" and pending.account_id is not None:
        label = queries.account_labels(conn).get(pending.account_id)
        if label is None:
            reply = "Essa conta não existe mais."
        else:
            report = import_statement(conn, pending.statement, pending.account_id)
            commit()
            del PENDING[token]  # só depois de gravar: banco travado deixa o botão valendo
            new = report.inserted - report.duplicates
            result = (f"Importado em {label}: {new} novos, "
                      f"{report.skipped + report.duplicates} já existiam.")
            if report.balance_note:
                result += f"\nSaldo: {report.balance_note}."
            reply = "Importado."
    else:
        reply = "Botão inválido."
    try:
        client.answer_callback(query["id"], reply[:200])
    except TelegramError as err:
        log.warning("answerCallbackQuery falhou (%s status=%s)", type(err).__name__, err.status)
    if keep_buttons:
        return
    message_id = query["message"].get("message_id")
    if message_id is not None:  # melhor esforço: tira os botões já usados
        try:
            client.edit_message_reply_markup(chat_id, message_id)
        except TelegramError:
            pass
    if chosen is not None:
        _send_summary(conn, client, chat_id, token, reply)
    elif result is not None:
        client.send_message(chat_id, result)
