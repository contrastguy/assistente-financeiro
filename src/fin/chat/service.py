"""Serviço de conversa: limite → contexto → IA → (consulta opcional) → proposta validada.

Desenho do acesso a dados (decidido em 02/12/2026): UMA chamada com contexto base (agregados +
transações dos últimos 30 dias). Se a IA precisar de mais, ela devolve `query` (filtros fechados)
e/ou `calc` (E3: cálculo fechado: comparar renda fixa, "e se", reserva...); o código executa e faz
UMA segunda chamada com o resultado. No máximo 2 chamadas por pergunta; só a primeira conta no
limite. Número de mercado ou de cálculo só vem do código: as premissas e fontes do cálculo são
anexadas pelo código à resposta, e percentual da IA que não está nos dados vira um aviso.

A IA só lê. A única "escrita" que ela expõe é `proposal`, validada pelo código e confirmada por
botão. Nenhum erro da IA derruba o bot nem vaza prompt/resposta para o log.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from fin.calc import requests as calc
from fin.chat import context as cx
from fin.chat import history, proposals
from fin.chat.claude_cli import AiError, Image
from fin.chat.mask import mask_document

log = logging.getLogger("fin.chat")

FALLBACK = ("Não consegui responder agora (limite ou falha do assistente). "
            "Os comandos /saldo /gastos /orcamento continuam funcionando.")
EMPTY = "Não entendi. Pode reformular?"
FILE_QUESTION = ("Resuma o arquivo e diga o que achou relevante para as minhas finanças "
                 "(valores, datas, vencimentos, cobranças estranhas).")
MAX_FILE_CHARS = 20_000


@dataclass(frozen=True)
class Attachment:
    """Arquivo que o usuário mandou. O conteúdo nunca vai para o banco nem para o log."""
    name: str
    text: str = ""
    images: tuple[Image, ...] = ()
    notes: tuple[str, ...] = ()
    new_entries: bool = True  # False: a IA não pode propor lançamento (ex.: OFX tem botão próprio)


@dataclass(frozen=True)
class ChatReply:
    text: str
    proposal_id: int | None = None
    chart: bytes | None = None
    main: str | None = None      # parte principal (sem as premissas); `text` segue completo (histórico)
    details: str = ""            # premissas e fontes: ficam atrás do botão "Ver detalhes"
    caption: str | None = None   # legenda curta do gráfico


def _no_commit() -> None:
    pass


def _file_name(attachment: Attachment) -> str:
    return " ".join(mask_document(attachment.name).split())[:80]


def _document(attachment: Attachment) -> str:
    """Bloco do arquivo no prompt: mascarado ANTES de cortar, para o corte não partir um dado."""
    body = mask_document(attachment.text)
    notes = list(attachment.notes)
    if len(body) > MAX_FILE_CHARS:
        body = body[:MAX_FILE_CHARS]
        notes.append("texto cortado: o arquivo é maior do que o que cabe aqui")
    lines = [f"Nome: {_file_name(attachment)}"]
    if attachment.images:
        lines.append(f"({len(attachment.images)} imagem(ns) anexada(s) a esta mensagem)")
    lines += [f"Observação: {n}" for n in notes]
    if body:
        lines += ["Conteúdo:", body]
    return "\n".join(lines)


def _call(conn, ai, now_utc: datetime, kind: str, prompt: str, images: tuple[Image, ...] = ()):
    """Chama a IA e registra o uso (sem conteúdo). Devolve AiResult ou None se falhou."""
    started = time.monotonic()
    try:
        extra = {"images": images} if images else {}
        result = ai.ask(cx.SYSTEM_PROMPT, prompt, cx.RESPONSE_SCHEMA, **extra)
    except AiError as err:
        history.record_call(conn, now_utc, kind, False, int((time.monotonic() - started) * 1000),
                            len(prompt), 0, error=type(err).__name__)
        log.error("IA falhou (%s)", type(err).__name__)
        return None
    history.record_call(conn, now_utc, kind, True, int((time.monotonic() - started) * 1000),
                        len(prompt), len(result.text), result.input_tokens,
                        result.output_tokens, result.cost_usd)
    return result


def answer(conn: sqlite3.Connection, ai, text: str, today: date, now_utc: datetime,
           commit: Callable[[], None] = _no_commit,
           per_hour: int = history.PER_HOUR, per_day: int = history.PER_DAY,
           attachment: Attachment | None = None) -> ChatReply:
    """Com `attachment`, `text` é a legenda (pode ser vazia)."""
    decision = history.check_rate(conn, now_utc, per_hour, per_day)
    if not decision.ok:
        return ChatReply(f"Já atingi o limite de {decision.reason}. Tente de novo em cerca de "
                         f"{decision.retry_in_minutes} min. Os comandos /saldo /gastos "
                         "/orcamento continuam funcionando.")
    past = history.todays_messages(conn, now_utc)  # antes de gravar a pergunta atual
    document, images = None, ()
    if attachment is None:
        history.save_message(conn, "user", text, now_utc)
    else:
        marker = f"[enviou um arquivo: {_file_name(attachment)}]"
        history.save_message(conn, "user", f"{marker} {text}".strip(), now_utc)
        document, images = _document(attachment), attachment.images
    question = text or FILE_QUESTION
    commit()  # nada de escrita pendente durante a chamada à IA
    snapshot = cx.build_snapshot(conn, today, now_utc)

    result = _call(conn, ai, now_utc, "chat",
                   cx.build_prompt(snapshot, past, question, document=document), images)
    extras: list[str] = []
    done: calc.CalcResult | None = None
    if result is not None and result.structured is not None:
        query = cx.parse_query(result.structured.get("query"))
        if query is not None:
            extras.append(cx.format_transactions(cx.query_transactions(conn, query)))
        request = calc.parse_calc(result.structured.get("calc"))
        if isinstance(request, calc.CalcRequest):
            done = calc.run(conn, request, today)
            extras.append("CÁLCULO FEITO PELO CÓDIGO (use só estes números):\n" + done.body)
        elif isinstance(request, calc.CalcError):
            extras.append(f"CÁLCULO RECUSADO: {request.reason}. Peça ao usuário o que falta.")
        if extras:
            result = _call(conn, ai, now_utc, "chat_query",
                           cx.build_prompt(snapshot, past, question,
                                           query_result="\n\n".join(extras), document=document),
                           images)
    if result is None:
        if done is not None:  # a IA falhou, mas os números existem: entrega sem o texto dela
            reply = "\n\n".join(x for x in (done.body, done.premises) if x)
            history.save_message(conn, "assistant", reply, now_utc)
            commit()
            return ChatReply(reply, None, done.chart, main=done.card or done.body,
                             details=done.premises if not done.card else "", caption=done.caption)
        commit()
        return ChatReply(FALLBACK)

    structured = result.structured or {}
    ai_text = (result.text or "").strip() or EMPTY
    reply = main = ai_text
    if done is not None and done.premises:
        reply = f"{reply}\n\n{done.premises}"
    allowed = "\n".join([snapshot, *extras, text, *(m["text"] for m in past),
                         done.premises if done else "", document or ""])
    # com imagem não há como saber de onde o percentual veio
    unsupported = [] if images else cx.unsupported_percentages(ai_text, allowed)
    if unsupported:
        warn = ("\n\n⚠️ Confira: os percentuais " + ", ".join(unsupported) + " não vieram dos"
                " dados nem do cálculo; trate como estimativa do assistente.")
        reply += warn
        main += warn
    proposal_id = None
    raw = structured.get("proposal")
    if raw is not None and attachment is not None:
        kind = raw.get("kind") if isinstance(raw, dict) else None
        if kind == "add_transaction" and not attachment.new_entries:
            raw = None
        elif kind != "add_transaction" and not text:
            # sem legenda, nada que o usuário escreveu pede mudança: o pedido viria do arquivo
            raw = None
            note = ("\n\n(Não preparei alterações a partir só do arquivo. Se quiser uma, mande "
                    "com uma legenda dizendo o quê.)")
            reply += note
            main += note
    if raw is not None:
        parsed = proposals.parse_proposal(conn, raw, today)
        if isinstance(parsed, proposals.ValidProposal):
            proposal_id = proposals.create(conn, parsed, now_utc, today)
            summary = conn.execute("SELECT summary FROM proposals WHERE id = ?",
                                   (proposal_id,)).fetchone()[0]
            reply = f"{reply}\n\n{summary}\nSalvar?"
            main = f"{main}\n\n{summary}\nSalvar?"
        else:
            note = f"\n\n(Não consegui montar uma alteração válida: {parsed.reason}.)"
            reply += note
            main += note
    history.save_message(conn, "assistant",
                         reply if attachment is None else mask_document(reply), now_utc)
    commit()
    return ChatReply(reply, proposal_id, done.chart if done is not None else None, main=main,
                     details=done.premises if done is not None else "",
                     caption=done.caption if done is not None else None)
