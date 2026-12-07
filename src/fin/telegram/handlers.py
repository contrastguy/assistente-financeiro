"""Tratamento das atualizações do Telegram: comandos, botão de silenciar e allowlist do chat.

Sem commit aqui: quem commita é o laço do bot.
"""
from __future__ import annotations

import calendar
import logging
import sqlite3
from collections.abc import Callable
from datetime import date, datetime, timezone

from fin import queries, stt
from fin.calc import goalproj, installments
from fin.cli import _MONTH_RE
from fin.chat import proposals
from fin.chat import service as chat_service
from fin.fmt import br_date, format_brl
from fin.market import report as market_report
from fin.market import store as market_store
from fin.normalize import local_date
from fin.organizer import goals as G
from fin.organizer import watch
from fin.organizer.budget import budget_status
from fin.report import closing as report_closing
from fin.report import service as report_service
from fin.telegram import invest as telegram_invest
from fin.telegram.client import TelegramError
from fin.telegram.delivery import split_text
from fin.vigia.rules import item_accounts_label

log = logging.getLogger("fin.handlers")

AJUDA = (
    "Comandos:\n"
    "/saldo - saldo de cada conta\n"
    "/gastos [AAAA-MM] - gastos por categoria no mês\n"
    "/faturas - faturas de cartão a vencer\n"
    "/orcamento [AAAA-MM] - gasto do mês contra o orçamento\n"
    "/vigias - seus avisos de limite (criados na conversa) e como removê-los\n"
    "/metas - suas metas, progresso, aporte necessário e data provável\n"
    "/fechamento [AAAA-MM] - fechamento do mês com gráficos (padrão: o mês passado; \"refazer\" gera de novo)\n"
    "/parcelas - compras parceladas em andamento e o que já está comprometido\n"
    "/cartoes - cartões de cada conta de cartão (para marcar um adicional como não seu)\n"
    "/mercado - CDI, Selic, IPCA, Focus e Tesouro, com a data de cada fonte\n"
    "/perfil - seu perfil de investidor (5 perguntas)\n"
    "/carteira - carteira sugerida e o raio-X do que você tem\n"
    "/investir 1000 - plano de onde aplicar; você aprova e compra\n"
    "/status - saúde das conexões\n"
    "/ajuda - esta lista\n"
    "Você também pode mandar um áudio com a pergunta."
)
LIVRE = "Ainda não converso livremente (vem na próxima etapa). Comandos: /ajuda"


def _saldo(conn: sqlite3.Connection) -> str:
    rows = queries.balances(conn)
    if not rows:
        return "Nenhuma conta."
    labels = queries.account_labels(conn)
    weights = queries.account_weights(conn)
    lines = []
    for r in rows:
        name = labels.get(r["id"], r["name"]) + queries.weight_tag(weights.get(r["id"]))
        line = f"{name}: {format_brl(r['balance_cents'])}"
        if r["available_limit_cents"] is not None or r["credit_limit_cents"] is not None:
            line += (f" (limite disponível {format_brl(r['available_limit_cents'])}"
                     f" de {format_brl(r['credit_limit_cents'])})")
        lines.append(line)
    return "\n".join(lines)


def _gastos(conn: sqlite3.Connection, arg: str | None, today: date) -> str:
    month = arg or today.strftime("%Y-%m")
    if not _MONTH_RE.fullmatch(month):
        return "Mês inválido. Use /gastos AAAA-MM."
    rows = queries.spending(conn, month)
    lines = [f"Gastos de {month[5:]}/{month[:4]}:"]
    lines += [f"{r['category']}: {format_brl(r['total_cents'])}" for r in rows]
    lines.append(f"Total: {format_brl(sum(r['total_cents'] for r in rows))}")
    return "\n".join(lines)


def _faturas(conn: sqlite3.Connection, today: date) -> str:
    rows = queries.upcoming_bills(conn, today)
    if not rows:
        return "Nenhuma fatura a vencer."
    return "\n".join(
        f"{br_date(r['due_date'])} {r['account_name']}: {format_brl(r['total_cents'])}"
        f" (mínimo {format_brl(r['minimum_cents'])})" for r in rows)


def _orcamento(conn: sqlite3.Connection, arg: str | None, today: date) -> str:
    month = arg or today.strftime("%Y-%m")
    if not _MONTH_RE.fullmatch(month):
        return "Mês inválido. Use /orcamento AAAA-MM."
    ref = date(int(month[:4]), int(month[5:]), 1)
    st = budget_status(conn, month, ref)
    if not st.lines:
        return "Ainda não tenho histórico suficiente para sugerir orçamento."
    head = f"Orçamento de {month[5:]}/{month[:4]}"
    if month == today.strftime("%Y-%m"):
        days = calendar.monthrange(today.year, today.month)[1]
        head += f" (dia {today.day} de {days})"
    lines = [head + ":"]
    for r in st.lines:
        flag = "⚠️ " if r["pct"] >= 100 else ""
        tag = " (ajustado)" if r["source"] == "manual" else ""
        lines.append(f"{flag}{r['category']}: {format_brl(r['spent_cents'])} de"
                     f" {format_brl(r['budget_cents'])} ({r['pct']}%){tag}")
    lines.append(f"Sem orçamento: {format_brl(st.unbudgeted_cents)}")
    return "\n".join(lines)


def _status(conn: sqlite3.Connection) -> str:
    active = {i for (i,) in conn.execute("SELECT id FROM items WHERE active = 1")}
    lines = []
    for r in queries.status(conn):
        if r["item_id"] not in active:
            continue
        consent = br_date(local_date(r["consent_expires_at"])) if r["consent_expires_at"] else "-"
        lines.append(f"{r['health_level']} {item_accounts_label(conn, r['item_id'])}: "
                     f"{r['health_message']} · consentimento até {consent}")
    return "\n".join(lines) or "Nenhuma conexão ativa."


def _metas(conn: sqlite3.Connection, today: date) -> str:
    text = goalproj.render_all(conn, market_store.load_snapshot(conn, today), today)
    if G.list_goals(conn):
        text += "\nPara criar, mudar ou remover uma meta, diga na conversa (eu mostro e você confirma)."
    return text


def _cartoes(conn: sqlite3.Connection, today: date) -> str:
    cards = queries.cards(conn, today)
    untagged = queries.cards_untagged_cents(conn, today)
    if not cards:
        return ("Ainda não identifiquei o final dos cartões (a Pluggy informa a cada sincronização;"
                " aparece nas próximas coletas).")
    labels = queries.account_labels(conn)
    lines = ["Cartões por final (gasto deste mês, sem pagamento de fatura):"]
    last = None
    for c in cards:
        if c["account_id"] != last:
            lines.append(f"{labels.get(c['account_id'], '?')}:")
            last = c["account_id"]
        shops = ", ".join(c["merchants"]) or "sem compras recentes"
        lines.append(f"- {c['alias']} (final {c['tail']}): {format_brl(c['month_cents'])}"
                     f"{queries.weight_tag(c['weight_pct'])}; compras: {shops}")
    if untagged:
        lines.append(f"Ainda sem final identificado neste mês: {format_brl(untagged)}.")
    lines.append("Para marcar um adicional como não seu, diga na conversa, por exemplo: \"o cartão"
                 " final 1234 não é meu\".")
    return "\n".join(lines)


def _command(conn: sqlite3.Connection, text: str, today: date, now_utc: datetime | None = None) -> str:
    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    if cmd in ("/start", "/ajuda"):
        return AJUDA
    if cmd == "/saldo":
        return _saldo(conn)
    if cmd == "/gastos":
        return _gastos(conn, parts[1] if len(parts) > 1 else None, today)
    if cmd == "/faturas":
        return _faturas(conn, today)
    if cmd == "/status":
        return _status(conn)
    if cmd == "/orcamento":
        return _orcamento(conn, parts[1] if len(parts) > 1 else None, today)
    if cmd == "/metas":
        return _metas(conn, today)
    if cmd == "/parcelas":
        return installments.render(installments.active(conn, today), today)
    if cmd == "/cartoes":
        return _cartoes(conn, today)
    if cmd == "/mercado":
        return market_report.market_text(market_store.load_snapshot(conn, today),
                                         now_utc or datetime.now(timezone.utc))
    return LIVRE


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


def _vigias(conn: sqlite3.Connection, today: date) -> tuple[str, list | None]:
    """Lista os vigias do usuário com o gasto atual; um botão por vigia remove."""
    rules = watch.list_rules(conn)
    if not rules:
        return ("Você ainda não tem vigias. Peça na conversa, por exemplo: "
                "\"me avise se delivery passar de R$ 300 no mês\".", None)
    lines = ["Seus vigias (avisam quando o gasto passa do limite; toque para remover):"]
    buttons: list[list[tuple[str, str]]] = []
    for i, r in enumerate(rules, 1):
        spent = watch.spent_cents(conn, r, today)
        lines.append(f"{i}. {watch.label(r)}: {format_brl(spent)} de {format_brl(r.limit_cents)}"
                     f" {watch.period_text(r.period)} ({spent * 100 // r.limit_cents}%)")
        if not buttons or len(buttons[-1]) >= 5:
            buttons.append([])
        buttons[-1].append((f"🗑 {i}", f"wr:{r.id}"))
    return "\n".join(lines), buttons


def _remove_watch(conn: sqlite3.Connection, data: str) -> str:
    """Botão de remover vigia (`wr:<id>`). O toque na lista gerada pelo código é a confirmação."""
    raw = data[3:]
    if not raw.isdigit():
        return "Vigia inválido."
    return ("Vigia removido." if watch.remove_rule(conn, int(raw))
            else "Esse vigia já foi removido.")


def _no_commit() -> None:
    pass


def _send_chart(client, chat_id: int, png: bytes | None) -> None:
    """Gráfico opcional depois do texto; qualquer falha é ignorada (o texto já é a resposta)."""
    send = getattr(client, "send_photo", None)
    if png is None or send is None:
        return
    try:
        send(chat_id, png)
    except TelegramError as err:
        log.warning("envio do gráfico falhou (status=%s)", err.status)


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
    try:
        client.send_chat_action(chat_id, "typing")
    except TelegramError:
        pass  # só o "digitando..."; a resposta segue
    reply = chat_service.answer(conn, ai, text, today, now_utc, commit)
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
    _send_chart(client, chat_id, reply.chart)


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
                  commit: Callable[[], None] = _no_commit, ai=None, transcriber=None) -> None:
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
        text = message.get("text")
        if not text or not text.strip():
            return
        text = text.strip()
        if text.startswith("/") and text.split()[0].split("@")[0].lower() in telegram_invest.COMMANDS:
            telegram_invest.command(conn, client, chat_id, text, today, now_utc, commit)
            return
        if text.startswith("/") and text.split()[0].split("@")[0].lower() == "/metas":
            client.send_message(chat_id, _metas(conn, today))
            _send_chart(client, chat_id, _goals_chart(conn, today))
            return
        if text.startswith("/") and text.split()[0].split("@")[0].lower() == "/fechamento":
            _fechamento(conn, client, chat_id, ai, text, today, now_utc, commit)
            return
        if text.startswith("/") and text.split()[0].split("@")[0].lower() == "/vigias":
            body, buttons = _vigias(conn, today)
            client.send_message(chat_id, body, buttons)
            return
        if text.startswith("/") or ai is None:
            reply = _command(conn, text, today, now_utc) if text.startswith("/") else LIVRE
            client.send_message(chat_id, reply)
            return
        _free_text(conn, client, chat_id, ai, text, today, now_utc, commit)
        return
    query = update.get("callback_query")
    if query is not None:
        if query.get("message", {}).get("chat", {}).get("id") != chat_id:
            return
        data = query.get("data") or ""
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
