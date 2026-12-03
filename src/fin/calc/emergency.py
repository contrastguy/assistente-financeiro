"""Reserva de emergência: quantos meses do seu custo de vida real o dinheiro de liquidez imediata cobre.

Custo de vida = mediana mensal do gasto total (mesmas exclusões do `fin gastos`: sem transferências,
investimentos e pagamento de fatura; parte do usuário nas contas compartilhadas) nos 6 meses
completos. Liquidez imediata = corrente + poupança disponíveis (faturas em aberto já descontadas).
Investimentos não entram: sem o vencimento/carência de cada um não dá para afirmar liquidez; são
listados à parte. O alvo em meses é uma referência, nunca uma recomendação.
"""
from __future__ import annotations

import sqlite3
import statistics
from dataclasses import dataclass
from datetime import date

from fin import queries
from fin.fmt import format_brl
from fin.organizer import budget as bud
from fin.organizer import goals as G

DEFAULT_TARGET_MONTHS = 6
MIN_MONTHS = 3


@dataclass(frozen=True)
class Emergency:
    cost_cents: int
    months_used: int
    liquid_cents: int
    accounts: list[tuple[str, int]]
    invested_cents: int
    covered_months: float
    target_months: int
    gap_cents: int


def compute(conn: sqlite3.Connection, today: date,
            target_months: int = DEFAULT_TARGET_MONTHS) -> Emergency | None:
    """None se não há ao menos 3 meses de histórico de gasto."""
    totals = [sum(r["total_cents"] for r in queries.spending(conn, m))
              for m in bud.previous_months(today, 6)]
    totals = [t for t in totals if t > 0]
    if len(totals) < MIN_MONTHS:
        return None
    cost = round(statistics.median(totals))
    avail = G.available_balances(conn, today)
    labels = queries.account_labels(conn)
    accounts = sorted(((labels[i], v) for i, v in avail.items() if v > 0), key=lambda x: -x[1])
    liquid = sum(v for _, v in accounts)
    invested = sum(t["balance_cents"] for t in queries.investments_summary(conn)["by_type"])
    return Emergency(cost, len(totals), liquid, accounts, invested, liquid / cost, target_months,
                     max(target_months * cost - liquid, 0))


def render(e: Emergency | None) -> str:
    if e is None:
        return ("Ainda não tenho 3 meses de histórico de gastos para calcular seu custo de vida;"
                " a reserva fica para quando houver.")
    months = f"{e.covered_months:.1f}".replace(".", ",")
    lines = [f"Reserva de emergência: seu dinheiro de liquidez imediata ({format_brl(e.liquid_cents)})"
             f" cobre {months} meses do seu custo de vida"
             f" ({format_brl(e.cost_cents)} por mês, mediana de {e.months_used} meses)."]
    lines += [f"- {name}: {format_brl(v)}" for name, v in e.accounts]
    if e.gap_cents > 0:
        lines.append(f"Para chegar a {e.target_months} meses (referência, não recomendação) faltam"
                     f" {format_brl(e.gap_cents)}.")
    else:
        lines.append(f"Isso passa dos {e.target_months} meses de referência (não é recomendação).")
    if e.invested_cents:
        lines.append(f"Investimentos ({format_brl(e.invested_cents)}) não entram na conta: não sei a"
                     " liquidez de cada um.")
    lines.append("Premissas: custo de vida = gasto total (sem transferências, investimentos e"
                 " pagamento de fatura; só a sua parte nas contas compartilhadas), não só o"
                 " essencial; liquidez = corrente + poupança disponíveis, já sem as faturas em"
                 " aberto.")
    return "\n".join(lines)
