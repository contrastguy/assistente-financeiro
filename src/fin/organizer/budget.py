"""Orçamento por categoria: automático (mediana de meses completos) + ajustes manuais.

O automático é calculado na hora (estável durante o mês, pois só olha meses completos);
só o ajuste manual é gravado (`budget_overrides`). Funções de domínio não fazem commit.
"""
from __future__ import annotations

import sqlite3
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timezone

from fin import queries
from fin.normalize import fold

MIN_MONTHS = 3  # com menos meses completos de histórico não há base para sugerir


@dataclass(frozen=True)
class BudgetLine:
    category: str
    amount_cents: int
    source: str  # 'auto' | 'manual'


@dataclass(frozen=True)
class BudgetStatus:
    lines: list[dict]  # category, budget_cents, spent_cents, pct, source
    unbudgeted_cents: int


def _month_key(d: date) -> str:
    return d.strftime("%Y-%m")


def previous_months(today: date, n: int) -> list[str]:
    """Os `n` meses completos anteriores ao mês de `today`, do mais recente ao mais antigo."""
    y, m = today.year, today.month
    out = []
    for _ in range(n):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        out.append(f"{y:04d}-{m:02d}")
    return out


def auto_budget(conn: sqlite3.Connection, today: date, months: int = 6) -> dict[str, int]:
    """Categoria -> centavos: mediana do gasto nos meses completos anteriores.

    Mês sem gasto na categoria conta 0. O primeiro mês com dado é ignorado (pode ser parcial).
    Menos de MIN_MONTHS meses usáveis -> {}. Mediana 0 -> categoria fora do orçamento.
    """
    first = conn.execute("SELECT MIN(substr(date, 1, 7)) FROM transactions").fetchone()[0]
    if first is None:
        return {}
    usable = [m for m in previous_months(today, months) if m > first]
    if len(usable) < MIN_MONTHS:
        return {}
    per_month = [{r["category"]: r["total_cents"] for r in queries.spending(conn, m)}
                 for m in usable]
    out: dict[str, int] = {}
    for cat in {c for month in per_month for c in month}:
        med = int(round(statistics.median(month.get(cat, 0) for month in per_month)))
        if med > 0:
            out[cat] = med
    return out


def overrides(conn: sqlite3.Connection) -> dict[str, int]:
    return {r[0]: r[1] for r in conn.execute("SELECT category, amount_cents FROM budget_overrides")}


def effective_budget(conn: sqlite3.Connection, today: date) -> dict[str, BudgetLine]:
    lines = {c: BudgetLine(c, v, "auto") for c, v in auto_budget(conn, today).items()}
    for cat, cents in overrides(conn).items():
        if cents == 0:
            lines.pop(cat, None)  # 0 = "sem orçamento nessa categoria"
        else:
            lines[cat] = BudgetLine(cat, cents, "manual")
    return lines


def budget_status(conn: sqlite3.Connection, month: str, today: date) -> BudgetStatus:
    budget = effective_budget(conn, today)
    spent = {r["category"]: r["total_cents"] for r in queries.spending(conn, month)}
    lines = [{"category": c, "budget_cents": b.amount_cents, "spent_cents": spent.get(c, 0),
              "pct": int(spent.get(c, 0) * 100 // b.amount_cents), "source": b.source}
             for c, b in budget.items()]
    lines.sort(key=lambda r: (-r["pct"], r["category"]))
    unbudgeted = sum(v for c, v in spent.items() if c not in budget)
    return BudgetStatus(lines, unbudgeted)


def set_override(conn: sqlite3.Connection, category: str, cents: int,
                 now_utc: datetime | None = None) -> None:
    now = (now_utc or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO budget_overrides(category, amount_cents, created_at) VALUES (?, ?, ?)"
        " ON CONFLICT(category) DO UPDATE SET amount_cents = excluded.amount_cents,"
        " created_at = excluded.created_at", (category, cents, now))


def clear_override(conn: sqlite3.Connection, category: str) -> bool:
    return conn.execute("DELETE FROM budget_overrides WHERE category = ?",
                        (category,)).rowcount > 0


def known_categories(conn: sqlite3.Connection) -> list[str]:
    """Categorias que existem no banco (efetivas) ou em regras do usuário, ordenadas."""
    rows = conn.execute(
        "SELECT category FROM v_transactions UNION SELECT category FROM category_rules"
    ).fetchall()
    return sorted({r[0] for r in rows})


def resolve_category(conn: sqlite3.Connection, name: object, budgetable: bool = False) -> str | None:
    """Nome canônico da categoria que casa com `name` (via fold), ou None.

    Única porta de entrada de nome de categoria vindo da IA: só existentes (decisão do
    usuário: sem categoria nova pelo chat). `budgetable` recusa as excluídas do gasto
    (pagamento de fatura, transferência própria, investimentos).
    """
    if not isinstance(name, str) or not name.strip():
        return None
    target = fold(name.strip())
    excluded = {fold(c) for c in queries.EXCLUDED_FROM_SPENDING}
    for cat in known_categories(conn):
        if fold(cat) == target:
            if budgetable and target in excluded:
                return None
            return cat
    return None
