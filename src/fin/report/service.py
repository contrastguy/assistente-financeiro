"""Fechamento mensal de ponta a ponta: montar, guardar, enfileirar, entregar.

- `build`: números (código) + análise (IA, opcional) + texto. Não grava nada.
- `store`: guarda o relatório (`monthly_reports`), que também é a trava contra fechar o mesmo mês 2x.
- `enqueue`: texto e gráficos em `report_items`, em ordem, para o bot entregar (respeita o silêncio).
- `auto_close`: o que o `fin fechamento --auto` (fim do run-sync) faz; nunca fala com o Telegram.
- `send_now`: `/fechamento` (resposta direta no chat).
Funções de domínio não fazem commit; `commit` é chamado antes de qualquer chamada lenta (IA, rede).
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from fin.report import analyst, closing
from fin.report import charts as report_charts
from fin.report.render import render
from fin.telegram.client import TelegramError
from fin.telegram.delivery import _transient, is_quiet, split_text
from fin.vigia.config import VigiaConfig
from fin.vigia.runner import _iso, schedule_time

log = logging.getLogger("fin.report")
_MAX_ATTEMPTS = 5


def _no_commit() -> None:
    pass


@dataclass(frozen=True)
class Built:
    closing: dict
    analysis: dict | None
    ai_status: str        # 'ok' | 'failed' | 'skipped'
    text: str

    def charts(self) -> list[tuple[str, bytes]]:
        return report_charts.build(self.closing)


def build(conn: sqlite3.Connection, ai, month: str, today: date, now_utc: datetime,
          commit: Callable[[], None] = _no_commit, cfg: VigiaConfig = VigiaConfig()) -> Built:
    c = closing.compute(conn, month, today, cfg)
    if ai is None:
        analysis, status = None, "skipped"
    else:
        result = analyst.write(conn, ai, c, now_utc, commit)
        analysis, status = result.analysis, result.status
    return Built(c, analysis, status, render(c, analysis, status))


def stored(conn: sqlite3.Connection, month: str) -> Built | None:
    row = conn.execute("SELECT closing_json, analysis_json, ai_status, text FROM monthly_reports"
                       " WHERE month = ?", (month,)).fetchone()
    if row is None:
        return None
    return Built(json.loads(row["closing_json"]),
                 json.loads(row["analysis_json"]) if row["analysis_json"] else None,
                 row["ai_status"], row["text"])


def store(conn: sqlite3.Connection, built: Built, now_utc: datetime, replace: bool = False) -> bool:
    """Guarda o relatório. False se o mês já tem um (e `replace` é falso). Com `replace`, apaga o
    anterior e os itens de entrega dele."""
    month = built.closing["month"]
    if replace:
        conn.execute("DELETE FROM monthly_reports WHERE month = ?", (month,))
    cur = conn.execute(
        "INSERT OR IGNORE INTO monthly_reports(month, generated_at, closing_json, analysis_json,"
        " ai_status, text) VALUES (?, ?, ?, ?, ?, ?)",
        (month, _iso(now_utc), json.dumps(built.closing, ensure_ascii=False),
         json.dumps(built.analysis, ensure_ascii=False) if built.analysis else None,
         built.ai_status, built.text))
    return cur.rowcount == 1


def enqueue(conn: sqlite3.Connection, built: Built, now_utc: datetime,
            cfg: VigiaConfig = VigiaConfig()) -> int:
    """Texto (seq 0) e uma foto por gráfico; devolve quantos itens entraram."""
    month = built.closing["month"]
    when = _iso(schedule_time(now_utc, "digest", cfg))
    rows = [(month, 0, "text", built.text, None, when)]
    rows += [(month, i, "photo", caption, png, when)
             for i, (caption, png) in enumerate(built.charts(), 1)]
    conn.executemany("INSERT INTO report_items(month, seq, kind, body, png, not_before)"
                     " VALUES (?, ?, ?, ?, ?, ?)", rows)
    return len(rows)


def auto_close(conn: sqlite3.Connection, ai, today: date, now_utc: datetime,
               commit: Callable[[], None] = _no_commit, cfg: VigiaConfig = VigiaConfig()) -> str | None:
    """Fecha o mês anterior ao de `today` se ainda não foi fechado. Devolve o mês ou None."""
    month = closing.prev_month(today.strftime("%Y-%m"))
    if conn.execute("SELECT 1 FROM monthly_reports WHERE month = ?", (month,)).fetchone():
        return None
    if not closing.has_data(conn, month):
        return None
    built = build(conn, ai, month, today, now_utc, commit, cfg)  # a IA roda sem escrita pendente
    if not store(conn, built, now_utc):  # outro processo fechou enquanto a IA pensava
        return None
    enqueue(conn, built, now_utc, cfg)
    commit()
    return month


def deliver(conn: sqlite3.Connection, client, chat_id: int, now_utc: datetime,
            commit: Callable[[], None] = _no_commit, cfg: VigiaConfig = VigiaConfig()) -> int:
    """Envia os itens devidos, em ordem. No horário de silêncio nada sai, nem item atrasado (o
    `not_before` pode ter passado com o PC desligado): espera o `quiet_end`. Erro passageiro para a rodada (mantém a ordem); erro
    permanente na 5ª tentativa tira só aquele item da fila. Devolve quantos saíram."""
    if is_quiet(now_utc, cfg):
        return 0
    due = conn.execute(
        "SELECT id, kind, body, png FROM report_items WHERE sent_at IS NULL AND not_before <= ?"
        " AND attempts < ? ORDER BY month, seq", (_iso(now_utc), _MAX_ATTEMPTS)).fetchall()
    sent = 0
    for row in due:
        try:
            if row["kind"] == "text":
                for part in split_text(row["body"]):
                    client.send_message(chat_id, part)
            else:
                client.send_photo(chat_id, row["png"], row["body"])
        except TelegramError as err:  # o texto do TelegramError não tem token
            transient = _transient(err)
            cap = _MAX_ATTEMPTS - 1 if transient else _MAX_ATTEMPTS
            attempts = conn.execute(
                "UPDATE report_items SET attempts = MIN(attempts + 1, ?), last_error = ? WHERE id = ?"
                " RETURNING attempts", (cap, str(err), row["id"])).fetchone()[0]
            commit()
            log.error("fechamento item %s: envio falhou (tentativa %s, status=%s)", row["id"],
                      attempts, err.status)
            if transient or attempts < _MAX_ATTEMPTS:
                break
            continue
        conn.execute("UPDATE report_items SET sent_at = ?, png = NULL WHERE id = ?",
                     (_iso(now_utc), row["id"]))
        commit()
        sent += 1
    return sent


def _drop_queued(conn: sqlite3.Connection, month: str, seq: int, now_utc: datetime,
                 commit: Callable[[], None]) -> None:
    """O `/fechamento` acabou de entregar este item: sai da fila automática para não chegar 2x.
    Mesma convenção da outbox: `sent_at` preenchido e o motivo em `last_error`."""
    conn.execute("UPDATE report_items SET sent_at = ?, png = NULL, last_error = ?"
                 " WHERE month = ? AND seq = ? AND sent_at IS NULL",
                 (_iso(now_utc), "cancelado: respondido pelo /fechamento", month, seq))
    commit()


class ReportError(Exception):
    """Pedido de fechamento que não dá para atender; a mensagem vai ao usuário."""


def send_now(conn: sqlite3.Connection, client, chat_id: int, ai, month: str, today: date,
             now_utc: datetime, commit: Callable[[], None] = _no_commit, redo: bool = False,
             cfg: VigiaConfig = VigiaConfig()) -> Built:
    """`/fechamento`: guardado → reenvia sem IA; mês fechado novo → gera, guarda e envia; mês atual
    → parcial, sem guardar. Manda texto e gráficos direto no chat; o que saiu por aqui deixa de
    estar na fila automática do mês (o que falhou continua nela)."""
    current = today.strftime("%Y-%m")
    if month > current:
        raise ReportError("Esse mês ainda não começou.")
    if not closing.has_data(conn, month):
        raise ReportError(f"Não tenho transações em {closing.month_label(month)}.")
    built = None if redo else stored(conn, month)
    if built is None:
        built = build(conn, ai, month, today, now_utc, commit, cfg)
        if month < current:
            store(conn, built, now_utc, replace=True)
            commit()
    for part in split_text(built.text):
        client.send_message(chat_id, part)
    _drop_queued(conn, month, 0, now_utc, commit)
    for seq, (caption, png) in enumerate(built.charts(), 1):
        try:
            client.send_photo(chat_id, png, caption)
        except TelegramError as err:
            log.warning("envio do gráfico do fechamento falhou (status=%s)", err.status)
            continue
        _drop_queued(conn, month, seq, now_utc, commit)
    return built
