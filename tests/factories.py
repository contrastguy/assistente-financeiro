"""Helpers de teste para popular o banco. Não fazem commit."""
from __future__ import annotations

import sqlite3

_TS = "2026-11-10T12:00:00+00:00"


def _count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"select count(*) from {table}").fetchone()[0]


def add_item(conn: sqlite3.Connection, item_id: str = "it1", level: str = "OK",
             message: str = "ok", active: int = 1) -> str:
    conn.execute(
        "insert into items(id, connector_id, connector_name, active, status, health_level,"
        " health_message, checked_at) values (?, 200, 'MeuPluggy', ?, 'UPDATED', ?, ?, ?)",
        (item_id, active, level, message, _TS))
    return item_id


def add_account(conn: sqlite3.Connection, name: str = "Conta", type: str = "BANK",
                subtype: str = "CHECKING_ACCOUNT", tail: str = "1234",
                item_id: str = "it1") -> int:
    n = _count(conn, "accounts") + 1
    cur = conn.execute(
        "insert into accounts(account_key, pluggy_account_id, item_id, type, subtype, name,"
        " number_tail, balance_cents, updated_at) values (?, ?, ?, ?, ?, ?, ?, 0, ?)",
        (f"pluggy:acc{n}", f"acc{n}", item_id, type, subtype, name, tail, _TS))
    return cur.lastrowid


def add_tx(conn: sqlite3.Connection, account_id: int, date: str, desc: str, cents: int,
           category: str | None = None, status: str = "POSTED",
           total_installments: int | None = None,
           installment_number: int | None = None) -> int:
    n = _count(conn, "transactions") + 1
    cur = conn.execute(
        "insert into transactions(account_id, source, external_id, date, description,"
        " amount_cents, pluggy_category, status, total_installments, installment_number,"
        " imported_at) values (?, 'pluggy', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (account_id, f"tx{n}", date, desc, cents, category, status, total_installments,
         installment_number, _TS))
    return cur.lastrowid


def add_bill(conn: sqlite3.Connection, account_id: int, due_date: str, total_cents: int,
             bill_id: str | None = None) -> str:
    if bill_id is None:
        bill_id = f"bill{_count(conn, 'bills') + 1}"
    conn.execute(
        "insert into bills(pluggy_bill_id, account_id, due_date, total_cents)"
        " values (?, ?, ?, ?)", (bill_id, account_id, due_date, total_cents))
    return bill_id


def add_history(conn: sqlite3.Connection, account_id: int,
                months: dict[str, dict[str, int]]) -> None:
    """months: {"2026-06": {"Restaurantes": 50000, ...}} -> uma saída por categoria no dia 10."""
    for month, cats in months.items():
        for cat, cents in cats.items():
            add_tx(conn, account_id, f"{month}-10", f"{cat} compra", -cents, category=cat)
