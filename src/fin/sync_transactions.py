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
    last = conn.execute(
        "SELECT MAX(date) FROM transactions"
        " WHERE account_id=? AND source='pluggy' AND status<>'PENDING'",
        (account_id,),
    ).fetchone()[0]
    if last is None:
        return today - timedelta(days=FIRST_SYNC_DAYS), today + timedelta(days=1)
    return date.fromisoformat(last) - timedelta(days=OVERLAP_DAYS), today + timedelta(days=1)


def sync_transactions(
    conn: sqlite3.Connection,
    client,
    account_id: int,
    pluggy_account_id: str,
    item_id: str,
    today: date,
    now: str | None = None,
) -> int:
    """Grava/atualiza as transações da conta e devolve quantas linhas foram gravadas.

    Não faz commit: o orquestrador controla a transação.
    """
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    date_from, date_to = _window(conn, account_id, today)
    txs = client.list_transactions(pluggy_account_id, date_from, date_to)

    seen: set[str] = set()
    written = 0
    for t in txs:
        tx_id = t.get("id") if isinstance(t, dict) else None
        if tx_id is not None:
            seen.add(tx_id)
        try:
            meta = t.get("creditCardMetadata") or {}
            row = (account_id, "pluggy", t["id"], item_id, local_date(t["date"]),
                   t.get("description") or "", signed_cents(t["amount"], t["type"]),
                   t.get("category"), t.get("status") or "POSTED",
                   meta.get("installmentNumber"), meta.get("totalInstallments"), now)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            log.warning("Transação ignorada (id=%s): %s", tx_id, type(exc).__name__)
            continue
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
    return written
