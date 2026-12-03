"""Sincronização incremental de transações."""
from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone

from fin.normalize import local_date, signed_cents

FIRST_SYNC_DAYS = 365
OVERLAP_DAYS = 7

log = logging.getLogger(__name__)


def _window(conn: sqlite3.Connection, account_id: int, today: date) -> tuple[date, date]:
    """Janela da coleta: 365 dias na primeira vez; depois último POSTED - 7 dias.

    Recua até o PENDING mais antigo da conta (R37): um pendente que nunca posta (ou posta
    com outro id) precisa voltar à janela para ser limpo, senão conta em dobro para sempre.
    """
    last, oldest_pending = conn.execute(
        "SELECT MAX(CASE WHEN status<>'PENDING' THEN date END),"
        "       MIN(CASE WHEN status='PENDING' THEN date END)"
        "  FROM transactions WHERE account_id=? AND source='pluggy'",
        (account_id,),
    ).fetchone()
    if last is None:
        start = today - timedelta(days=FIRST_SYNC_DAYS)
    else:
        start = date.fromisoformat(last) - timedelta(days=OVERLAP_DAYS)
    if oldest_pending is not None:
        start = min(start, date.fromisoformat(oldest_pending))
    return start, today + timedelta(days=1)


def _card_tail(raw) -> str | None:
    """Final do cartão (só dígitos, 2 a 8); qualquer outra coisa não vale."""
    if isinstance(raw, str) and raw.isascii() and raw.isdigit() and 2 <= len(raw) <= 8:
        return raw
    return None


def _tx_id(raw) -> str | None:
    """Id da Pluggy como texto; None se ausente ou de tipo inesperado (bool não vale)."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return str(raw)
    if isinstance(raw, str) and raw:
        return raw
    return None


def sync_transactions(
    conn: sqlite3.Connection,
    client,
    account_id: int,
    pluggy_account_id: str,
    item_id: str,
    today: date,
    now: str | None = None,
    stats: dict[str, int] | None = None,
) -> int:
    """Grava/atualiza as transações da conta e devolve quantas linhas foram gravadas.

    Transações malformadas são ignoradas com aviso (id + classe do erro); se `stats` vier,
    a contagem é somada em stats["transacoes_ignoradas"].
    Não faz commit: o orquestrador controla a transação.
    """
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    date_from, date_to = _window(conn, account_id, today)
    txs = client.list_transactions(pluggy_account_id, date_from, date_to)

    seen: set[str] = set()
    written = skipped = 0
    for t in txs:
        tx_id = _tx_id(t.get("id") if isinstance(t, dict) else None)
        if tx_id is not None:
            seen.add(tx_id)  # mesmo se o resto for inválido: o pendente dele não é apagado
        try:
            if tx_id is None:
                raise ValueError("id")
            meta = t.get("creditCardMetadata") or {}
            row = (account_id, "pluggy", tx_id, item_id, local_date(t["date"]),
                   t.get("description") or "", signed_cents(t["amount"], t["type"]),
                   t.get("category"), t.get("status") or "POSTED",
                   meta.get("installmentNumber"), meta.get("totalInstallments"), now)
            conn.execute(
                """INSERT INTO transactions(account_id, source, external_id, item_id, date,
                       description, amount_cents, pluggy_category, status, installment_number,
                       total_installments, imported_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(source, external_id) DO UPDATE SET
                       account_id=excluded.account_id, item_id=excluded.item_id,
                       date=excluded.date, description=excluded.description,
                       amount_cents=excluded.amount_cents,
                       pluggy_category=excluded.pluggy_category, status=excluded.status,
                       installment_number=excluded.installment_number,
                       total_installments=excluded.total_installments,
                       imported_at=excluded.imported_at""",
                row,
            )
            tail = _card_tail(meta.get("cardNumber"))
            if tail is not None:
                conn.execute(
                    "INSERT INTO transaction_cards(transaction_id, card_tail)"
                    " SELECT id, ? FROM transactions WHERE source='pluggy' AND external_id=?"
                    " ON CONFLICT(transaction_id) DO UPDATE SET card_tail=excluded.card_tail",
                    (tail, tx_id))
        except (KeyError, ValueError, TypeError, AttributeError, sqlite3.IntegrityError) as exc:
            # só id e classe: a mensagem do sqlite/valor pode trazer dados da transação
            log.warning("Transação ignorada (id=%s): %s", tx_id, type(exc).__name__)
            skipped += 1
            continue
        written += 1

    pending = conn.execute(
        "SELECT id, external_id FROM transactions"
        " WHERE account_id=? AND source='pluggy' AND status='PENDING' AND date BETWEEN ? AND ?",
        (account_id, date_from.isoformat(), date_to.isoformat()),
    ).fetchall()
    gone = [r["id"] for r in pending if r["external_id"] not in seen]
    if gone:
        marks = ",".join("?" * len(gone))
        # reconcile refaz o pareamento no fim da rodada; a FK não pode abortar o sync
        conn.execute(
            f"UPDATE transactions SET duplicate_of=NULL WHERE duplicate_of IN ({marks})", gone
        )
        conn.executemany("DELETE FROM transactions WHERE id=?", [(i,) for i in gone])
    if stats is not None:
        stats["transacoes_ignoradas"] = stats.get("transacoes_ignoradas", 0) + skipped
    return written
