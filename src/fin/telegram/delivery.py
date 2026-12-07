"""Entrega: fila (outbox), horário de silêncio, resumo diário e quebra de texto.

Commit só pelo callable que o laço do bot passa ao flush_outbox.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import datetime

from fin.telegram.client import TelegramError
from fin.vigia.config import VigiaConfig
from fin.vigia.runner import _TZ, _iso

log = logging.getLogger("fin.delivery")

_LIMIT = 4000
_ROW = 8
_MAX_BUTTONS = 100  # limite do teclado inline do Telegram
_MAX_ATTEMPTS = 5  # erro permanente nessa tentativa tira a linha da fila (fila morta)


def _transient(err: TelegramError) -> bool:
    """Sem resposta, 429 ou 5xx: vale tentar de novo depois, na mesma ordem."""
    return err.status is None or err.status == 429 or err.status >= 500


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
    count = 0
    for i, (alert_id, text, silenceable, _) in enumerate(rows, 1):
        lines.append(f"{i}. {text}")
        if silenceable and count < _MAX_BUTTONS:  # além de 100 o item fica só no texto
            count += 1
            if not buttons or len(buttons[-1]) >= _ROW:
                buttons.append([])
            buttons[-1].append([f"🔕 {i}", f"sup:{alert_id}"])
    cur = conn.execute(
        "INSERT INTO outbox(text, buttons_json, not_before, created_at, urgency)"
        " VALUES (?, ?, ?, ?, 'digest')",
        ("\n".join(lines), json.dumps(buttons) if buttons else None, _iso(now_utc),
         _iso(now_utc)))
    outbox_id = cur.lastrowid
    conn.executemany("UPDATE alerts SET status = 'digested', outbox_id = ? WHERE id = ?",
                     [(outbox_id, r[0]) for r in rows])
    return outbox_id


def _no_commit() -> None:
    pass


_RESOLVED_SQL = """
    SELECT COUNT(*), COALESCE(SUM(resolved), 0) FROM (
        SELECT CASE WHEN a.rule = 'connection' AND a.target LIKE 'item:%' AND EXISTS (
                   SELECT 1 FROM items i
                    WHERE 'item:' || i.id = a.target
                      AND (i.active = 0 OR i.health_level = 'OK'))
               THEN 1 ELSE 0 END AS resolved
          FROM alerts a WHERE a.outbox_id = ?)"""


def _connection_resolved(conn: sqlite3.Connection, outbox_id: int) -> bool:
    """True se a linha só carrega alertas de conexão de item que já voltou a OK (ou saiu).

    Alerta de renovação de consentimento (`account:`) não conta: continua valendo.
    """
    total, resolved = conn.execute(_RESOLVED_SQL, (outbox_id,)).fetchone()
    return total > 0 and total == resolved


def flush_outbox(conn: sqlite3.Connection, client, chat_id: int, now_utc: datetime,
                 commit: Callable[[], None] = _no_commit, cfg: VigiaConfig = VigiaConfig()) -> int:
    """Envia as linhas devidas, em ordem de id; devolve quantas saíram.

    No horário de silêncio só saem as linhas urgentes; as outras esperam o `quiet_end`, mesmo
    atrasadas (o `not_before` pode ter passado com o PC desligado).

    Não faz commit por conta própria: chama `commit` (o laço do bot passa conn.commit) logo
    depois de marcar cada linha como enviada ou registrar a falha, para nenhuma escrita ficar
    pendente durante o próximo envio e uma linha já entregue não sair de novo.

    Texto acima do limite vai em várias mensagens, botões só na última, e
    telegram_message_id guarda o id da última parte. Se o envio falha no meio, registra o erro
    (attempts, last_error e log ERROR) e para a rodada; na próxima a linha inteira é reenviada
    (partes já entregues podem repetir).

    Fila morta: erro permanente (4xx que não é 429) na 5ª tentativa deixa a linha com
    attempts = 5, fora do SELECT, e a rodada segue com a próxima. Erro passageiro (sem resposta,
    429, 5xx) não leva à fila morta: o contador dele para em 4.
    """
    due = conn.execute(
        "SELECT id, text, buttons_json FROM outbox WHERE sent_at IS NULL AND not_before <= ?"
        " AND attempts < ? AND (urgency = 'urgent' OR NOT ?) ORDER BY id",
        (_iso(now_utc), _MAX_ATTEMPTS, is_quiet(now_utc, cfg))).fetchall()
    sent = 0
    for row_id, text, buttons_json in due:
        if _connection_resolved(conn, row_id):
            # Convenção (sem coluna nova): linha descartada = sent_at preenchido, sem
            # telegram_message_id e com last_error "descartado...". alerts.status fica 'queued'.
            conn.execute(
                "UPDATE outbox SET sent_at = ?, last_error = ? WHERE id = ?",
                (_iso(now_utc), "descartado: conexão já normalizada", row_id))
            commit()
            log.info("outbox %s: alerta de conexão já resolvido, descartado", row_id)
            continue
        buttons =([[(b[0], b[1]) for b in r] for r in json.loads(buttons_json)]
                   if buttons_json else None)
        parts = split_text(text)
        try:
            message_id = None
            for i, part in enumerate(parts):
                last = i == len(parts) - 1
                message_id = client.send_message(chat_id, part, buttons if last else None)
        except TelegramError as err:  # o texto do TelegramError não tem token
            transient = _transient(err)
            cap = _MAX_ATTEMPTS - 1 if transient else _MAX_ATTEMPTS
            attempts = conn.execute(
                "UPDATE outbox SET attempts = MIN(attempts + 1, ?), last_error = ? WHERE id = ?"
                " RETURNING attempts", (cap, str(err), row_id)).fetchone()[0]
            commit()
            dead = not transient and attempts >= _MAX_ATTEMPTS
            log.error("outbox %s: envio falhou (tentativa %s, status=%s): %s%s", row_id,
                      attempts, err.status, err.description,
                      " - descartada (fila morta)" if dead else "")
            if dead:
                continue
            break
        conn.execute("UPDATE outbox SET sent_at = ?, telegram_message_id = ? WHERE id = ?",
                     (_iso(now_utc), message_id, row_id))
        commit()
        sent += 1
    return sent
