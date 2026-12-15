"""Tratamento das atualizações do Telegram: comandos, botão de silenciar e allowlist do chat.

Sem commit aqui: quem commita é o laço do bot.
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Sequence
from datetime import date, datetime, timezone

from fin import queries, stt
from fin.calc import goalproj, installments
from fin.cli import _MONTH_RE
from fin.chat import proposals
from fin.chat import service as chat_service
from fin.fmt import format_brl
from fin.market import report as market_report
from fin.market import store as market_store
from fin.organizer import goals as G
from fin.organizer import watch
from fin.report import closing as report_closing
from fin.report import service as report_service
from fin.telegram import cards, view
from fin.telegram import files as telegram_files
from fin.telegram import invest as telegram_invest
from fin.telegram.client import TelegramError
from fin.telegram.delivery import split_text
from fin.telegram import details as details_store
from fin.telegram.reply import send_card, send_reply, send_text, show_details, typing

log = logging.getLogger("fin.handlers")

AJUDA = cards.AJUDA
LIVRE = "Ainda não converso livremente (vem na próxima etapa). Comandos: /ajuda"


def _gastos(conn: sqlite3.Connection, arg: str | None, today: date) -> cards.Card:
    month = arg or today.strftime("%Y-%m")
    if not _MONTH_RE.fullmatch(month):
        return cards.text_card("Mês inválido. Use /gastos AAAA-MM.")
    return cards.gastos(conn, month)


def _orcamento(conn: sqlite3.Connection, arg: str | None, today: date) -> cards.Card:
    month = arg or today.strftime("%Y-%m")
    if not _MONTH_RE.fullmatch(month):
        return cards.text_card("Mês inválido. Use /orcamento AAAA-MM.")
    return cards.orcamento(conn, month, today)


def _metas(conn: sqlite3.Connection, today: date) -> cards.Card:
    text = goalproj.render_all(conn, market_store.load_snapshot(conn, today), today)
    card = cards.plain_card(text, split_at="Premissas e fontes")
    if G.list_goals(conn):
        hint = view.plain("Para criar, mudar ou remover uma meta, diga na conversa (eu mostro e você"
                          " confirma).")
        card = cards.Card(view.Html(f"{card.text}\n\n{view.italic(view.strip_tags(hint))}"),
                          card.details, _goals_chart(conn, today), "Progresso das metas")
    return card


def _command(conn: sqlite3.Connection, text: str, today: date,
             now_utc: datetime | None = None) -> cards.Card:
    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    arg = parts[1] if len(parts) > 1 else None
    if cmd in ("/start", "/ajuda"):
        return cards.Card(AJUDA)
    if cmd == "/saldo":
        return cards.saldo(conn)
    if cmd == "/gastos":
        return _gastos(conn, arg, today)
    if cmd == "/faturas":
        return cards.faturas(conn, today)
    if cmd == "/status":
        return cards.status(conn)
    if cmd == "/orcamento":
        return _orcamento(conn, arg, today)
    if cmd == "/metas":
        return _metas(conn, today)
    if cmd == "/parcelas":
        return cards.parcelas(installments.active(conn, today), today)
    if cmd == "/cartoes":
        return cards.cartoes(conn, today)
    if cmd == "/mercado":
        return cards.mercado(market_store.load_snapshot(conn, today),
                             now_utc or datetime.now(timezone.utc))
    return cards.text_card(LIVRE)


def _suppress(conn: sqlite3.Connection, data: str, now_utc: datetime) -> str:
    try:
        alert_id = int(data[4:])
    except ValueError:
        alert_id = None
    row = conn.execute("SELECT rule, target, silenceable FROM alerts WHERE id = ?",
                       (alert_id,)).fetchone() if alert_id is not None else None
    if row is None or not row[2]:
        return "Esse aviso não pode ser silenciado."
    conn.execute("INSERT OR IGNORE INTO alert_suppressions(rule, target, created_at)"
                 " VALUES (?, ?, ?)",
                 (row[0], row[1], now_utc.isoformat(timespec="seconds")))
    return "Ok, não aviso mais sobre isso."


def _decide_proposal(conn: sqlite3.Connection, data: str, now_utc: datetime) -> str:
    """Botão Salvar (`pr:ok:<id>`) ou Cancelar (`pr:no:<id>`). Id lixo não grava nada."""
    parts = data.split(":")
    if len(parts) != 3 or parts[1] not in ("ok", "no") or not parts[2].isdigit():
        return "Proposta inválida."
    proposal_id = int(parts[2])
    if parts[1] == "no":
        return ("Cancelado." if proposals.cancel(conn, proposal_id, now_utc)
                else "Essa proposta já foi decidida ou expirou.")
    return proposals.apply(conn, proposal_id, now_utc).message


def _vigias(conn: sqlite3.Connection, today: date) -> cards.Card:
    """Lista os vigias do usuário com o gasto atual; um botão por vigia remove."""
    rules = watch.list_rules(conn)
    if not rules:
        return cards.text_card("Você ainda não tem vigias. Peça na conversa, por exemplo: "
                               "\"me avise se delivery passar de R$ 300 no mês\".")
    lines = ["Seus vigias (avisam quando o gasto passa do limite; toque para remover):"]
    buttons: list[list[tuple[str, str]]] = []
    for i, r in enumerate(rules, 1):
        spent = watch.spent_cents(conn, r, today)
        lines.append(f"{i}. {watch.label(r)}: {format_brl(spent)} de {format_brl(r.limit_cents)}"
                     f" {watch.period_text(r.period)} ({spent * 100 // r.limit_cents}%)")
        if not buttons or len(buttons[-1]) >= 5:
            buttons.append([])
        buttons[-1].append((f"🗑 {i}", f"wr:{r.id}"))
    return cards.Card(view.plain("\n".join(lines)), buttons=buttons)


def _remove_watch(conn: sqlite3.Connection, data: str) -> str:
    """Botão de remover vigia (`wr:<id>`). O toque na lista gerada pelo código é a confirmação."""
    raw = data[3:]
    if not raw.isdigit():
        return "Vigia inválido."
    return ("Vigia removido." if watch.remove_rule(conn, int(raw))
            else "Esse vigia já foi removido.")


def _no_commit() -> None:
    pass


def _goals_chart(conn: sqlite3.Connection, today: date) -> bytes | None:
    from fin import charts
    goals = G.list_goals(conn)
    if not goals:
        return None
    prog = G.progress(conn, today)
    return charts.progress_chart([
        (g.name, prog[g.id].pct, f"{format_brl(prog[g.id].saved_cents)} DE {format_brl(g.target_cents)}")
        for g in goals])


def _fechamento(conn: sqlite3.Connection, client, chat_id: int, ai, text: str, today: date,
                now_utc: datetime, commit: Callable[[], None]) -> None:
    """`/fechamento [AAAA-MM] [refazer]`: texto e gráficos do mês (padrão: o mês passado)."""
    args = [a.lower() for a in text.split()[1:]]
    redo = "refazer" in args
    months = [a for a in args if a != "refazer"]
    if len(months) > 1 or (months and not _MONTH_RE.fullmatch(months[0])):
        client.send_message(chat_id, "Use /fechamento ou /fechamento AAAA-MM (ex.: /fechamento 2026-11);"
                                     " acrescente \"refazer\" para gerar de novo.")
        return
    month = months[0] if months else report_closing.prev_month(today.strftime("%Y-%m"))
    try:
        client.send_chat_action(chat_id, "typing")
    except TelegramError:
        pass  # só o "digitando..."
    try:
        report_service.send_now(conn, client, chat_id, ai, month, today, now_utc, commit, redo=redo)
    except report_service.ReportError as err:
        client.send_message(chat_id, str(err))


def _free_text(conn: sqlite3.Connection, client, chat_id: int, ai, text: str, today: date,
               now_utc: datetime, commit: Callable[[], None]) -> None:
    """Pergunta livre: `typing`, serviço de conversa e, se há proposta, botões Salvar/Cancelar."""
    typing(client, chat_id)
    reply = chat_service.answer(conn, ai, text, today, now_utc, commit)
    send_reply(conn, client, chat_id, reply, commit)


def _audio(conn: sqlite3.Connection, client, chat_id: int, ai, transcriber, media: dict,
           today: date, now_utc: datetime, commit: Callable[[], None]) -> None:
    """Áudio: transcreve no PC, mostra o que entendeu e segue como pergunta digitada."""
    if ai is None:
        client.send_message(chat_id, LIVRE)
        return
    if transcriber is None:
        client.send_message(chat_id, "Ainda não ouço áudio: falta instalar o modelo no PC "
                                     "(uv run python -m fin audio --instalar) e reiniciar o bot.")
        return
    if ((media.get("duration") or 0) > stt.MAX_SECONDS
            or (media.get("file_size") or 0) > stt.MAX_BYTES):
        client.send_message(chat_id, f"Áudio longo demais (máximo {stt.MAX_SECONDS // 60} minutos).")
        return
    try:
        client.send_chat_action(chat_id, "typing")
    except TelegramError:
        pass
    try:
        data = client.download_file(media["file_id"], stt.MAX_BYTES)
        text = transcriber.transcribe(data).strip()
    except TelegramError as err:
        log.warning("download de áudio falhou (status=%s)", err.status)
        client.send_message(chat_id, "Não consegui baixar o áudio. Pode mandar de novo?")
        return
    except stt.SttError as err:
        client.send_message(chat_id, str(err))
        return
    if not text:
        client.send_message(chat_id, "Não ouvi nada no áudio. Pode repetir ou escrever?")
        return
    for part in split_text(f"🎤 Entendi: «{text}»"):  # para você conferir números e nomes
        client.send_message(chat_id, part)
    _free_text(conn, client, chat_id, ai, text, today, now_utc, commit)


def handle_update(conn: sqlite3.Connection, client, chat_id: int, update: dict,
                  today: date, now_utc: datetime,
                  commit: Callable[[], None] = _no_commit, ai=None, transcriber=None,
                  pdf_passwords: Sequence[str] = ()) -> None:
    """Trata uma atualização; só o chat autorizado é atendido, o resto é ignorado.

    `commit` (o laço do bot passa conn.commit) é chamado depois de gravar o silêncio e antes
    da chamada HTTP, para nenhuma escrita ficar pendente durante a rede. `ai` (um ClaudeCli)
    liga a conversa livre; sem ele, texto que não é comando recebe o aviso `LIVRE`.
    """
    message = update.get("message")
    if message is not None:
        if message.get("chat", {}).get("id") != chat_id:
            return
        media = message.get("voice") or message.get("audio")
        if media is not None:
            _audio(conn, client, chat_id, ai, transcriber, media, today, now_utc, commit)
            return
        if any(k in message for k in ("document", "photo", "video", "video_note")):
            telegram_files.message(conn, client, chat_id, ai, message, today, now_utc, commit,
                                   pdf_passwords, LIVRE)
            return
        text = message.get("text")
        if not text or not text.strip():
            return
        text = text.strip()
        if text.startswith("/") and text.split()[0].split("@")[0].lower() in telegram_invest.COMMANDS:
            telegram_invest.command(conn, client, chat_id, text, today, now_utc, commit)
            return
        if text.startswith("/") and text.split()[0].split("@")[0].lower() == "/metas":
            send_card(client, chat_id, _metas(conn, today))
            return
        if text.startswith("/") and text.split()[0].split("@")[0].lower() == "/fechamento":
            _fechamento(conn, client, chat_id, ai, text, today, now_utc, commit)
            return
        if text.startswith("/") and text.split()[0].split("@")[0].lower() == "/vigias":
            send_card(client, chat_id, _vigias(conn, today))
            return
        if text.startswith("/") or ai is None:
            send_card(client, chat_id, _command(conn, text, today, now_utc)
                      if text.startswith("/") else cards.text_card(LIVRE))
            return
        _free_text(conn, client, chat_id, ai, text, today, now_utc, commit)
        return
    query = update.get("callback_query")
    if query is not None:
        if query.get("message", {}).get("chat", {}).get("id") != chat_id:
            return
        data = query.get("data") or ""
        if data.startswith(details_store.PREFIX):
            notice = show_details(client, chat_id, data)
            try:
                client.answer_callback(query["id"], notice)
            except TelegramError:
                pass  # só o aviso do toque; os detalhes já foram enviados
            return
        if data.startswith("fx:"):
            telegram_files.callback(conn, client, chat_id, query, now_utc, commit)
            return
        if data.startswith(("pf", "pl:")):
            telegram_invest.callback(conn, client, chat_id, query, today, now_utc, commit)
            return
        if data.startswith("sup:"):
            reply = _suppress(conn, data, now_utc)
            commit()
            try:
                client.answer_callback(query["id"], reply)
            except TelegramError as err:
                # o silêncio já vale; só a confirmação no Telegram falhou (sem texto, sem token)
                log.warning("answerCallbackQuery falhou (%s status=%s); silêncio mantido",
                            type(err).__name__, err.status)
        elif data.startswith("wr:"):
            reply = _remove_watch(conn, data)
            commit()
            try:
                client.answer_callback(query["id"], reply)
            except TelegramError as err:
                log.warning("answerCallbackQuery falhou (%s status=%s); remoção mantida",
                            type(err).__name__, err.status)
            message_id = query["message"].get("message_id")
            if message_id is not None:  # a lista ficou velha: sem botões, rode /vigias de novo
                try:
                    client.edit_message_reply_markup(chat_id, message_id)
                except TelegramError:
                    pass
        elif data.startswith("pr:"):
            reply = _decide_proposal(conn, data, now_utc)
            commit()
            try:
                client.answer_callback(query["id"], reply[:200])
            except TelegramError as err:
                # a decisão já foi gravada; só a confirmação no Telegram falhou
                log.warning("answerCallbackQuery falhou (%s status=%s); decisão mantida",
                            type(err).__name__, err.status)
            message_id = query["message"].get("message_id")
            if message_id is not None:  # melhor esforço: tira os botões já usados
                try:
                    client.edit_message_reply_markup(chat_id, message_id)
                except TelegramError:
                    pass
