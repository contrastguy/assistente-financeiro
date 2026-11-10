"""Entrega: fila (outbox), horário de silêncio, resumo diário e quebra de texto. Não faz commit."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime

from fin.telegram.client import TelegramError
from fin.vigia.config import VigiaConfig
from fin.vigia.runner import _TZ, _iso

_LIMIT = 4000
_ROW = 8


def split_text(text: str, limit: int = _LIMIT) -> list[str]:
    """Quebra em fronteira de linha, mantendo o \\n (então "".join(partes) == text).

    Linha maior que o limite é cortada em pedaços de `limit` caracteres.
    """
    parts: list[str] = []
    cur = ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(line[:limit])
            line = line[limit:]
        if len(cur) + len(line) > limit:
            parts.append(cur)
            cur = ""
        cur += line
    if cur:
        parts.append(cur)
    return parts or [""]


def is_quiet(now_utc: datetime, cfg: VigiaConfig) -> bool:
    """Horário de silêncio: hora local fora de [quiet_end, quiet_start) (igual a schedule_time)."""
    return not (cfg.quiet_end <= now_utc.astimezone(_TZ).hour < cfg.quiet_start)


def digest_due(now_utc: datetime, oldest_pending_utc: datetime, cfg: VigiaConfig) -> bool:
    """Resumo vence fora do silêncio, a partir de digest_hour ou se o pendente é de dia anterior."""
    if is_quiet(now_utc, cfg):
        return False
    now = now_utc.astimezone(_TZ)
    return (now.hour >= cfg.digest_hour
            or oldest_pending_utc.astimezone(_TZ).date() < now.date())


def build_digest(conn: sqlite3.Connection, now_utc: datetime, cfg: VigiaConfig) -> int | None:
    """Junta os pending_digest numa única linha da outbox; devolve o id ou None."""
    rows = conn.execute(
        "SELECT id, text, silenceable, created_at FROM alerts"
        " WHERE status = 'pending_digest' ORDER BY id").fetchall()
    if not rows:
        return None
    oldest = min(datetime.fromisoformat(r[3]) for r in rows)
    if not digest_due(now_utc, oldest, cfg):
        return None
    n = len(rows)
    local = now_utc.astimezone(_TZ)
    lines = [f"📋 Resumo do dia {local:%d/%m}: {n} {'item' if n == 1 else 'itens'}"]
    buttons: list[list[list[str]]] = []
    for i, (alert_id, text, silenceable, _) in enumerate(rows, 1):
        lines.append(f"{i}. {text}")
        if silenceable:
            if not buttons or len(buttons[-1]) >= _ROW:
                buttons.append([])
            buttons[-1].append([f"🔕 {i}", f"sup:{alert_id}"])
    cur = conn.execute(
        "INSERT INTO outbox(text, buttons_json, not_before, created_at) VALUES (?, ?, ?, ?)",
        ("\n".join(lines), json.dumps(buttons) if buttons else None, _iso(now_utc),
         _iso(now_utc)))
    outbox_id = cur.lastrowid
    conn.executemany("UPDATE alerts SET status = 'digested', outbox_id = ? WHERE id = ?",
                     [(outbox_id, r[0]) for r in rows])
    return outbox_id


def _no_commit() -> None:
    pass


def flush_outbox(conn: sqlite3.Connection, client, chat_id: int, now_utc: datetime,
                 commit: Callable[[], None] = _no_commit) -> int:
    """Envia as linhas devidas, em ordem de id; devolve quantas saíram.

    Não faz commit por conta própria: chama `commit` (o laço do bot passa conn.commit) logo
    depois de marcar cada linha como enviada ou registrar a falha, para nenhuma escrita ficar
    pendente durante o próximo envio e uma linha já entregue não sair de novo.

    Texto acima do limite vai em várias mensagens, botões só na última, e
    telegram_message_id guarda o id da última parte. Se o envio falha no meio, registra o erro
    e para a rodada; na próxima a linha inteira é reenviada (partes já entregues podem repetir).
    """
    due = conn.execute(
        "SELECT id, text, buttons_json FROM outbox WHERE sent_at IS NULL AND not_before <= ?"
        " ORDER BY id", (_iso(now_utc),)).fetchall()
    sent = 0
    for row_id, text, buttons_json in due:
        buttons = ([[(b[0], b[1]) for b in r] for r in json.loads(buttons_json)]
                   if buttons_json else None)
        parts = split_text(text)
        try:
            message_id = None
            for i, part in enumerate(parts):
                last = i == len(parts) - 1
                message_id = client.send_message(chat_id, part, buttons if last else None)
        except TelegramError as err:
            conn.execute("UPDATE outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                         (str(err), row_id))
            commit()
            break
        conn.execute("UPDATE outbox SET sent_at = ?, telegram_message_id = ? WHERE id = ?",
                     (_iso(now_utc), message_id, row_id))
        commit()
        sent += 1
    return sent
