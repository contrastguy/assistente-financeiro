"""Dados de exemplo da E7: mercado, gastos, perfil e investimentos como a Pluggy traz."""
from datetime import date, datetime, timezone

from fin.invest import profile as P
from fin.market import store
from fin.market.b3 import Quote
from fin.market.tesouro import TesouroRow
from tests.factories import add_account, add_history, add_item

TODAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
ARROJADO = (3, 2, 2, 2, 2)
MODERADO = (2, 2, 2, 2, 2)


def tesouro(kind, maturity, rate, pu, base="2026-12-04"):
    return TesouroRow(kind, maturity, base, rate, rate + 0.12, pu, pu - 10)


def market(conn, quotes=True, base="2026-12-04"):
    store.save_tesouro(conn, [
        tesouro("Tesouro Selic", "2027-03-01", 0.07, 20_000.0, base),
        tesouro("Tesouro Selic", "2029-03-01", 0.07, 20_000.0, base),
        tesouro("Tesouro IPCA+", "2032-08-15", 7.55, 3_000.0, base),
        tesouro("Tesouro IPCA+", "2035-05-15", 7.53, 2_600.0, base),
        tesouro("Tesouro IPCA+", "2040-08-15", 7.25, 1_800.0, base),
        tesouro("Tesouro IPCA+ com Juros Semestrais", "2040-08-15", 7.2, 4_000.0, base),
        tesouro("Tesouro Prefixado", "2027-01-01", 13.5, 990.0, base),
        tesouro("Tesouro Prefixado", "2031-01-01", 14.4, 580.0, base),
    ], NOW.isoformat())
    if quotes:
        store.save_quotes(conn, [Quote("BOVA11", base, 16_755), Quote("ACWI11", base, 1_816),
                                 Quote("XFIX11", base, 1_267)], NOW.isoformat())


def household(conn, liquid_cents=10_000_000, monthly_cost=300_000):
    """Banco com 6 meses de gasto e poupança: reserva de 6 meses = 6 x custo."""
    add_item(conn)
    acc = add_account(conn)
    add_history(conn, acc, {f"2026-{m:02d}": {"Mercado": monthly_cost} for m in range(6, 12)})
    conn.execute("UPDATE accounts SET balance_cents = ? WHERE id = ?", (liquid_cents, acc))
    return acc


def with_profile(conn, answers=MODERADO):
    return P.save(conn, answers, NOW)


def investment(conn, type_, subtype, name, balance, code=None, issuer=None, due=None,
               rate_type=None, invested=None, key=None, day="2026-12-07"):
    key = key or f"{name}-{code}"
    row = conn.execute("SELECT id FROM investments WHERE inv_key = ?", (key,)).fetchone()
    if row:
        conn.execute("UPDATE investments SET balance_cents = ? WHERE id = ?", (balance, row[0]))
        inv_id = row[0]
    else:
        inv_id = conn.execute(
            "INSERT INTO investments(inv_key, pluggy_investment_id, item_id, type, subtype, name,"
            " code, issuer, balance_cents, invested_cents, due_date, rate_type, updated_at)"
            " VALUES (?, ?, 'it1', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (key, key, type_, subtype, name, code, issuer, balance, invested, due, rate_type,
             NOW.isoformat())).lastrowid
    conn.execute("INSERT OR REPLACE INTO investment_snapshots(investment_id, date, balance_cents)"
                 " VALUES (?, ?, ?)", (inv_id, day, balance))
    return inv_id
