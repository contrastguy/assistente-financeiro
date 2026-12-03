"""Parcelas em andamento: o que já está comprometido nos próximos meses.

A Pluggy informa número e total de parcelas em cada lançamento. Agrupa por (conta, descrição sem a
marca de parcela, total, valor), pega a parcela mais recente e projeta as restantes mês a mês.
Compra cuja última parcela vista é antiga (mais de 45 dias) não entra: a série pode ter sido
encerrada ou cancelada.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

from fin import queries
from fin.calc.scenarios import add_months
from fin.chat.mask import clean_description
from fin.fmt import format_brl
from fin.normalize import fold

STALE_DAYS = 45
CALENDAR_MONTHS = 6
_MARK = re.compile(r"\b(parc(ela)?\.?\s*)?\d{1,2}\s*(/|de)\s*\d{1,2}\b|\bparc(ela)?\b\.?", re.I)


@dataclass(frozen=True)
class Installment:
    description: str
    account: str
    number: int
    total: int
    amount_cents: int        # valor da parcela (a parte do usuário)
    remaining: int           # parcelas que faltam
    last_date: str

    @property
    def remaining_cents(self) -> int:
        return self.remaining * self.amount_cents

    def due_months(self) -> list[tuple[int, int]]:
        d = date.fromisoformat(self.last_date[:10])
        return [add_months(d, k) for k in range(1, self.remaining + 1)]


def _normalize(description: str) -> str:
    return " ".join(fold(_MARK.sub(" ", description)).split())


def active(conn: sqlite3.Connection, today: date) -> list[Installment]:
    labels = queries.account_labels(conn)
    rows = conn.execute(
        f"""SELECT v.account_id, v.description, v.date, v.amount_cents, v.my_cents,
                   v.installment_number, v.total_installments
              FROM v_transactions v JOIN accounts a ON a.id = v.account_id
             WHERE {queries._VISIBLE} AND v.total_installments > 1 AND v.installment_number >= 1
               AND v.amount_cents < 0 AND v.weight_pct > 0 AND v.status = 'POSTED'
             ORDER BY v.date, v.id""").fetchall()
    best: dict[tuple, sqlite3.Row] = {}
    for r in rows:
        key = (r["account_id"], _normalize(r["description"]), r["total_installments"],
               r["amount_cents"])
        if key not in best or (r["installment_number"], r["date"]) >= (
                best[key]["installment_number"], best[key]["date"]):
            best[key] = r
    cutoff = (today - timedelta(days=STALE_DAYS)).isoformat()
    out = []
    for r in best.values():
        remaining = r["total_installments"] - r["installment_number"]
        if remaining <= 0 or r["date"][:10] < cutoff:
            continue
        out.append(Installment(clean_description(r["description"], 40), labels.get(
            r["account_id"], ""), r["installment_number"], r["total_installments"],
            -r["my_cents"], remaining, r["date"][:10]))
    out.sort(key=lambda i: (-i.remaining_cents, i.description))
    return out


def calendar(items: list[Installment], today: date) -> list[tuple[str, int]]:
    """Compromisso mês a mês (a partir do mês de `today`)."""
    months = [add_months(today, k) for k in range(CALENDAR_MONTHS)]
    return [(f"{m:02d}/{y}", sum(i.amount_cents for i in items if (y, m) in i.due_months()))
            for y, m in months]


def render(items: list[Installment], today: date) -> str:
    if not items:
        return "Nenhuma compra parcelada em andamento."
    per_month = sum(i.amount_cents for i in items)
    total = sum(i.remaining_cents for i in items)
    lines = [f"Parcelas em andamento: {len(items)} {'compra' if len(items) == 1 else 'compras'},"
             f" {format_brl(per_month)} por mês;"
             f" faltam {format_brl(total)} no total."]
    for i in items:
        end = add_months(date.fromisoformat(i.last_date), i.remaining)
        lines.append(f"- {i.description} ({i.account}): parcela {i.number}/{i.total} de"
                     f" {format_brl(i.amount_cents)}; faltam {i.remaining} (termina em"
                     f" {end[1]:02d}/{end[0]}, {format_brl(i.remaining_cents)})")
    lines.append("Próximos meses: " + "; ".join(f"{m} {format_brl(v)}" for m, v in
                                                 calendar(items, today)))
    lines.append("Estimativa pela última parcela vista de cada compra (mesmo valor nas próximas).")
    return "\n".join(lines)
