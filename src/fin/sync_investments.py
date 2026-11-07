"""Sincronização de investimentos, snapshots diários e movimentações."""
from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, timezone

from fin.normalize import local_date, to_cents
from fin.pluggy.client import PluggyError
from fin.sync_accounts import resolve_key_clash

log = logging.getLogger(__name__)

_BAD = (KeyError, ValueError, TypeError, AttributeError, ArithmeticError, sqlite3.IntegrityError)

_COLS = ("pluggy_investment_id", "item_id", "type", "subtype", "name", "code", "isin",
         "issuer", "balance_cents", "invested_cents", "quantity", "rate", "rate_type",
         "due_date", "updated_at")


def _enrich(client, inv: dict) -> tuple[dict, bool]:
    """A lista não traz isin/dueDate: mescla o detalhe (campos não nulos do detalhe vencem).

    Devolve (investimento, detalhe_obtido).
    """
    try:
        detail = client.get_investment(inv["id"])
    except PluggyError as exc:
        log.warning("Detalhe do investimento indisponível (id=%s): %s", inv.get("id"),
                    type(exc).__name__)
        return inv, False
    if not isinstance(detail, dict):
        return inv, False
    return {**inv, **{k: v for k, v in detail.items() if v is not None}}, True


def _values(item: dict, inv: dict, now: str) -> dict:
    if not isinstance(inv.get("id"), str) or not inv["id"]:
        raise ValueError("id")
    if inv.get("balance") is None:
        raise ValueError("balance")
    due = inv.get("dueDate")
    return {
        "pluggy_investment_id": inv["id"], "item_id": item["id"], "type": inv["type"],
        "subtype": inv.get("subtype"), "name": inv["name"], "code": inv.get("code"),
        "isin": inv.get("isin"), "issuer": inv.get("issuer"),
        "balance_cents": to_cents(inv["balance"]),
        "invested_cents": to_cents(inv.get("amountOriginal")),
        "quantity": inv.get("quantity"), "rate": inv.get("rate"),
        "rate_type": inv.get("rateType"),
        # vencimento é data de calendário (meia-noite UTC): converter fuso o deslocaria um dia
        "due_date": date.fromisoformat(due[:10]).isoformat() if due else None,
        "updated_at": now,
    }


def _base_key(item: dict, v: dict) -> str:
    return f"{item['connector']['id']}:{v['isin'] or v['code'] or v['name']}:{v['due_date'] or ''}"


def _upsert_investment(conn, v: dict, inv_key: str) -> int:
    cols = ", ".join(_COLS)
    marks = ",".join("?" * (len(_COLS) + 1))
    sets = ", ".join(f"{c}=excluded.{c}" for c in _COLS)
    return conn.execute(
        f"INSERT INTO investments(inv_key, {cols}) VALUES ({marks})"
        f" ON CONFLICT(inv_key) DO UPDATE SET {sets} RETURNING id",
        (inv_key, *(v[c] for c in _COLS)),
    ).fetchone()[0]


def _update_existing(conn, db_id: int, v: dict) -> None:
    keep = ("pluggy_investment_id", "item_id", "type", "subtype", "name", "issuer",
            "balance_cents", "invested_cents", "quantity", "rate", "rate_type", "updated_at")
    conn.execute(
        f"UPDATE investments SET {', '.join(c + '=?' for c in keep)} WHERE id=?",
        (*(v[c] for c in keep), db_id),
    )


def _snapshot(conn, db_id: int, today: date, balance_cents: int) -> None:
    conn.execute(
        """INSERT INTO investment_snapshots(investment_id, date, balance_cents)
           VALUES (?,?,?)
           ON CONFLICT(investment_id, date) DO UPDATE SET
               balance_cents=excluded.balance_cents""",
        (db_id, today.isoformat(), balance_cents),
    )


def _count(stats: dict[str, int] | None, key: str, n: int = 1) -> None:
    if stats is not None and n:
        stats[key] = stats.get(key, 0) + n


def _sync_transactions(conn, client, pluggy_id: str, investment_id: int,
                       stats: dict[str, int] | None = None) -> None:
    try:
        txs = client.list_investment_transactions(pluggy_id) or []
    except PluggyError as exc:
        log.warning("Movimentações indisponíveis (id=%s): %s", pluggy_id, type(exc).__name__)
        return
    rows, seen, skipped = [], set(), 0
    for t in txs:
        tid = t.get("id") if isinstance(t, dict) else None
        if tid is not None:
            seen.add(tid)
        try:
            if not isinstance(tid, str) or not tid:
                raise ValueError("id")
            rows.append((tid, investment_id, local_date(t["date"]), t["type"],
                         t.get("quantity"), to_cents(t.get("value")), to_cents(t["amount"])))
        except _BAD as exc:
            log.warning("Movimentação ignorada (id=%s): %s", tid, type(exc).__name__)
            skipped += 1
    # após renovação o item recebe novos ids: pareia sobras do banco por (data, tipo, valor)
    orphans = [
        r for r in conn.execute(
            "SELECT pluggy_tx_id, date, type, amount_cents FROM investment_transactions"
            " WHERE investment_id=?", (investment_id,))
        if r["pluggy_tx_id"] not in seen
    ]
    for row in rows:
        exists = conn.execute("SELECT 1 FROM investment_transactions WHERE pluggy_tx_id=?",
                              (row[0],)).fetchone()
        old_id = None
        if not exists:
            for i, o in enumerate(orphans):
                if (o["date"], o["type"], o["amount_cents"]) == (row[2], row[3], row[6]):
                    old_id = orphans.pop(i)["pluggy_tx_id"]
                    break
        if old_id is not None:
            conn.execute("UPDATE investment_transactions SET pluggy_tx_id=? WHERE pluggy_tx_id=?",
                         (row[0], old_id))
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
    _count(stats, "movimentacoes_ignoradas", skipped)


def sync_investments(
    conn: sqlite3.Connection, client, item: dict, today: date, now: str | None = None,
    stats: dict[str, int] | None = None,
) -> int:
    """Grava investimentos, snapshot de hoje e movimentações; devolve quantos investimentos.

    Investimentos que sumiram da resposta permanecem no banco. Não faz commit.
    Se `stats` vier, soma os ignorados em stats["investimentos_ignorados"] e
    stats["movimentacoes_ignoradas"].
    """
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    prepared = []  # (id pluggy, valores, detalhe_ok, chave base)
    for raw in client.list_investments(item["id"]) or []:
        inv_id = raw.get("id") if isinstance(raw, dict) else None
        try:
            inv, detail_ok = _enrich(client, raw)
            v = _values(item, inv, now)
            prepared.append((inv_id, v, detail_ok, _base_key(item, v) if detail_ok else None))
        except _BAD as exc:
            log.warning("Investimento ignorado (id=%s): %s", inv_id, type(exc).__name__)
            _count(stats, "investimentos_ignorados")

    counts: dict[str, int] = {}
    for _, _, _, key in prepared:
        if key is not None:
            counts[key] = counts.get(key, 0) + 1

    if not conn.in_transaction:
        conn.execute("BEGIN")  # SAVEPOINT fora de transação faria o RELEASE comitar
    written = 0
    for inv_id, v, detail_ok, key in prepared:
        conn.execute("SAVEPOINT inv")
        try:
            if detail_ok:
                if counts[key] > 1:
                    key = f"{key}:{inv_id}"
                key = resolve_key_clash(conn, "investments", "inv_key", key, item["id"],
                                        [v["issuer"], item["id"]])
                db_id = _upsert_investment(conn, v, key)
            else:
                row = conn.execute("SELECT id FROM investments WHERE pluggy_investment_id=?",
                                   (inv_id,)).fetchone()
                if row is None:
                    log.warning("Investimento ignorado sem detalhe (id=%s)", inv_id)
                    _count(stats, "investimentos_ignorados")
                    conn.execute("RELEASE inv")
                    continue
                db_id = row["id"]
                _update_existing(conn, db_id, v)
            _snapshot(conn, db_id, today, v["balance_cents"])
            inv_stats: dict[str, int] = {}
            _sync_transactions(conn, client, inv_id, db_id, inv_stats)
        except _BAD as exc:
            log.warning("Investimento ignorado (id=%s): %s", inv_id, type(exc).__name__)
            _count(stats, "investimentos_ignorados")
            conn.execute("ROLLBACK TO inv")
            conn.execute("RELEASE inv")
            continue
        conn.execute("RELEASE inv")
        _count(stats, "movimentacoes_ignoradas", inv_stats.get("movimentacoes_ignoradas", 0))
        written += 1
    return written
