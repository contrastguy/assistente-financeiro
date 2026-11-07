"""Sincronização de investimentos, snapshots diários e movimentações."""
from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, timezone

from fin.normalize import local_date, to_cents
from fin.pluggy.client import PluggyError

log = logging.getLogger(__name__)

_BAD = (KeyError, ValueError, TypeError, AttributeError, ArithmeticError)


def _enrich(client, inv: dict) -> dict:
    """A lista não traz isin/dueDate: mescla o detalhe (campos do detalhe vencem)."""
    try:
        detail = client.get_investment(inv["id"])
    except PluggyError as exc:
        log.warning("Detalhe do investimento indisponível (id=%s): %s", inv.get("id"),
                    type(exc).__name__)
        return inv
    return {**inv, **detail} if isinstance(detail, dict) else inv


def _upsert_investment(conn, item: dict, inv: dict, now: str) -> int:
    connector_id = item["connector"]["id"]
    # vencimento é data de calendário (meia-noite UTC): converter fuso o deslocaria um dia
    due = date.fromisoformat(inv["dueDate"][:10]).isoformat() if inv.get("dueDate") else None
    isin, code, name = inv.get("isin"), inv.get("code"), inv["name"]
    inv_key = f"{connector_id}:{isin or code or name}:{due or ''}"
    row = (inv_key, inv["id"], item["id"], inv["type"], inv.get("subtype"), name, code, isin,
           inv.get("issuer"), to_cents(inv["balance"]), to_cents(inv.get("amountOriginal")),
           inv.get("quantity"), inv.get("rate"), inv.get("rateType"), due, now)
    return conn.execute(
        """INSERT INTO investments(inv_key, pluggy_investment_id, item_id, type, subtype, name,
               code, isin, issuer, balance_cents, invested_cents, quantity, rate, rate_type,
               due_date, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(inv_key) DO UPDATE SET
               pluggy_investment_id=excluded.pluggy_investment_id, item_id=excluded.item_id,
               type=excluded.type, subtype=excluded.subtype, name=excluded.name,
               code=excluded.code, isin=excluded.isin, issuer=excluded.issuer,
               balance_cents=excluded.balance_cents, invested_cents=excluded.invested_cents,
               quantity=excluded.quantity, rate=excluded.rate, rate_type=excluded.rate_type,
               due_date=excluded.due_date, updated_at=excluded.updated_at
           RETURNING id""",
        row,
    ).fetchone()[0]


def _sync_transactions(conn, client, pluggy_id: str, investment_id: int) -> None:
    try:
        txs = client.list_investment_transactions(pluggy_id)
    except PluggyError as exc:
        log.warning("Movimentações indisponíveis (id=%s): %s", pluggy_id, type(exc).__name__)
        return
    for t in txs:
        try:
            row = (t["id"], investment_id, local_date(t["date"]), t["type"],
                   t.get("quantity"), to_cents(t.get("value")), to_cents(t["amount"]))
        except _BAD as exc:
            log.warning("Movimentação ignorada (id=%s): %s",
                        t.get("id") if isinstance(t, dict) else None, type(exc).__name__)
            continue
        conn.execute(
            """INSERT INTO investment_transactions(pluggy_tx_id, investment_id, date, type,
                   quantity, value_cents, amount_cents)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(pluggy_tx_id) DO UPDATE SET
                   investment_id=excluded.investment_id, date=excluded.date,
                   type=excluded.type, quantity=excluded.quantity,
                   value_cents=excluded.value_cents, amount_cents=excluded.amount_cents""",
            row,
        )


def sync_investments(
    conn: sqlite3.Connection, client, item: dict, today: date, now: str | None = None
) -> int:
    """Grava investimentos, snapshot de hoje e movimentações; devolve quantos investimentos.

    Investimentos que sumiram da resposta permanecem no banco. Não faz commit.
    """
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    written = 0
    for raw in client.list_investments(item["id"]):
        inv_id = raw.get("id") if isinstance(raw, dict) else None
        try:
            inv = _enrich(client, raw)
            db_id = _upsert_investment(conn, item, inv, now)
            conn.execute(
                """INSERT INTO investment_snapshots(investment_id, date, balance_cents)
                   VALUES (?,?,?)
                   ON CONFLICT(investment_id, date) DO UPDATE SET
                       balance_cents=excluded.balance_cents""",
                (db_id, today.isoformat(), to_cents(inv["balance"])),
            )
        except _BAD as exc:
            log.warning("Investimento ignorado (id=%s): %s", inv_id, type(exc).__name__)
            continue
        _sync_transactions(conn, client, inv["id"], db_id)
        written += 1
    return written
