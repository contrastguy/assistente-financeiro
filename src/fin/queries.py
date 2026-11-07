"""Consultas somente leitura usadas pela CLI.

Conexoes devem vir de fin.db.connect (registra `fold`, usada pela view v_transactions).
"""
from __future__ import annotations

import sqlite3
from datetime import date

from fin.normalize import fold

# Nomes legiveis; spending compara via fold (sem maiusculas/acentos) com a categoria efetiva.
# Pluggy (https://docs.pluggy.ai/docs/transaction-categories ; GET /categories):
#   "Credit card payment" (pagamento de fatura), "Same person transfer" (+ " - Cash/PIX/TED"),
#   e investimentos: "Investments", "Automatic investment", "Fixed income", "Mutual funds",
#   "Variable income", "Margin", "Pension". A doc nao tem categorias "application/redemption".
# Mais os nomes que o usuario usa em regras proprias.
EXCLUDED_FROM_SPENDING: frozenset[str] = frozenset({
    "Credit card payment",
    "Same person transfer",
    "Same person transfer - Cash",
    "Same person transfer - PIX",
    "Same person transfer - TED",
    "Investments",
    "Automatic investment",
    "Fixed income",
    "Mutual funds",
    "Variable income",
    "Margin",
    "Pension",
    "Transferência própria",
    "Pagamento de fatura",
})

# Contas visiveis (R30): manuais, ou da Pluggy com item ativo.
_VISIBLE = (
    "(a.account_key LIKE 'manual:%' OR "
    "(a.pluggy_account_id IS NOT NULL AND EXISTS "
    "(SELECT 1 FROM items i WHERE i.id = a.item_id AND i.active = 1)))"
)


def _rows(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def balances(conn: sqlite3.Connection) -> list[dict]:
    return _rows(conn, f"""
        SELECT a.name, a.type, a.subtype, a.balance_cents,
               a.available_limit_cents, a.credit_limit_cents
          FROM accounts a WHERE {_VISIBLE} ORDER BY a.type, a.name, a.id""")


def spending(conn: sqlite3.Connection, month: str) -> list[dict]:
    """Gasto por categoria efetiva no mes 'YYYY-MM' (por `date`), todas as contas.

    Soma -amount_cents (estornos reduzem a categoria). Categorias em EXCLUDED_FROM_SPENDING
    (comparadas via fold: sem diferenciar maiusculas/acentos/NFD, R31) e categorias com total liquido <= 0 (so estornos) ficam fora. Ordem decrescente.
    Transacoes PENDING contam (por desenho: sao saidas reais; reconcile/limpeza tratam a troca).
    """
    folded = sorted({fold(c) for c in EXCLUDED_FROM_SPENDING})
    marks = ",".join("?" * len(folded))
    rows = _rows(conn, f"""
        SELECT category, -SUM(amount_cents) AS total_cents
          FROM v_transactions
         WHERE substr(date, 1, 7) = ? AND fold(category) NOT IN ({marks})
         GROUP BY category""", (month, *folded))
    out = [r for r in rows if r["total_cents"] > 0]
    out.sort(key=lambda r: (-r["total_cents"], r["category"]))
    return out


def upcoming_bills(conn: sqlite3.Connection, today: date) -> list[dict]:
    return _rows(conn, f"""
        SELECT b.pluggy_bill_id, a.name AS account_name, b.due_date,
               b.total_cents, b.minimum_cents
          FROM bills b JOIN accounts a ON a.id = b.account_id
         WHERE b.due_date >= ? AND {_VISIBLE}
         ORDER BY b.due_date, b.pluggy_bill_id""", (today.isoformat(),))


def investments_summary(conn: sqlite3.Connection) -> dict:
    """{"by_type": [{type, balance_cents, invested_cents, count}], "assets": [{name, type,
    subtype, balance_cents, invested_cents, due_date, issuer}]}.

    So ativos cujo ultimo snapshot e o ultimo snapshot do seu item (R1); sumidos ficam ocultos.
    invested_cents do tipo soma apenas os valores conhecidos (NULL conta como 0).
    """
    assets = _rows(conn, """
        SELECT v.name, v.type, v.subtype, v.balance_cents, v.invested_cents, v.due_date, v.issuer
          FROM investments v
         WHERE (SELECT MAX(s.date) FROM investment_snapshots s WHERE s.investment_id = v.id)
             = (SELECT MAX(s.date) FROM investment_snapshots s
                  JOIN investments w ON w.id = s.investment_id WHERE w.item_id = v.item_id)
         ORDER BY v.type, v.name, v.id""")
    by_type: dict[str, dict] = {}
    for a in assets:
        t = by_type.setdefault(a["type"], {"type": a["type"], "balance_cents": 0,
                                           "invested_cents": 0, "count": 0})
        t["balance_cents"] += a["balance_cents"]
        t["invested_cents"] += a["invested_cents"] or 0
        t["count"] += 1
    return {"by_type": list(by_type.values()), "assets": assets}


def status(conn: sqlite3.Connection) -> list[dict]:
    return _rows(conn, """
        SELECT i.id AS item_id, i.connector_name, i.health_level, i.health_message,
               i.checked_at,
               (SELECT MAX(r.finished_at) FROM sync_runs r
                 WHERE r.item_id = i.id AND r.ok = 1) AS last_ok_sync
          FROM items i ORDER BY i.active DESC, i.connector_name, i.id""")
