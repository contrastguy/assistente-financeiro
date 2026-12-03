"""Vigias do usuário: "me avise se <categoria ou estabelecimento> passar de R$ X no mês/semana".

Criados só por proposta confirmada (`chat/proposals.py`) e removidos pelo botão do `/vigias`.
Quem avisa é o Vigia (`rule_watch`). Sem commit aqui.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from fin.normalize import fold
from fin.queries import EXCLUDED_FROM_SPENDING

KINDS = ("category", "merchant")
PERIODS = ("month", "week")
MAX_RULES = 20
_PERIOD_TEXT = {"month": "no mês", "week": "na semana"}


@dataclass(frozen=True)
class WatchRule:
    id: int
    kind: str
    target: str
    limit_cents: int
    period: str


def list_rules(conn: sqlite3.Connection) -> list[WatchRule]:
    return [WatchRule(r["id"], r["kind"], r["target"], r["limit_cents"], r["period"])
            for r in conn.execute(
                "SELECT id, kind, target, limit_cents, period FROM watch_rules ORDER BY id")]


def add_rule(conn: sqlite3.Connection, kind: str, target: str, limit_cents: int, period: str,
             now_utc: datetime | None = None) -> int:
    now = (now_utc or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    return conn.execute(
        "INSERT INTO watch_rules(kind, target, limit_cents, period, created_at)"
        " VALUES (?, ?, ?, ?, ?)", (kind, target, limit_cents, period, now)).lastrowid


def remove_rule(conn: sqlite3.Connection, rule_id: int) -> bool:
    return conn.execute("DELETE FROM watch_rules WHERE id = ?", (rule_id,)).rowcount > 0


def period_bounds(today: date, period: str) -> tuple[date, date, str]:
    """(início, fim, chave) do período corrente. Semana = segunda a domingo (ISO)."""
    if period == "week":
        start = today - timedelta(days=today.weekday())
        iso = today.isocalendar()
        return start, start + timedelta(days=6), f"{iso[0]}-W{iso[1]:02d}"
    start = today.replace(day=1)
    nxt = (start + timedelta(days=32)).replace(day=1)
    return start, nxt - timedelta(days=1), today.strftime("%Y-%m")


def period_text(period: str) -> str:
    return _PERIOD_TEXT[period]


def label(rule: WatchRule) -> str:
    return rule.target if rule.kind == "category" else f"gastos com '{rule.target}'"


def spent_cents(conn: sqlite3.Connection, rule: WatchRule, today: date) -> int:
    """Gasto no período corrente, com a mesma regra do `fin gastos` (cartão: líquido de
    estorno; demais contas: só saídas; categorias de transferência/investimento fora)."""
    start, end, _ = period_bounds(today, rule.period)
    excluded = sorted({fold(c) for c in EXCLUDED_FROM_SPENDING})
    marks = ",".join("?" * len(excluded))
    if rule.kind == "category":
        cond, arg = "fold(v.category) = fold(?)", rule.target
    else:
        cond, arg = "instr(fold(v.description), fold(?)) > 0", rule.target
    total = conn.execute(
        f"SELECT COALESCE(SUM(CASE WHEN a.type = 'CREDIT' OR v.amount_cents < 0"
        f" THEN -v.amount_cents ELSE 0 END), 0)"
        f" FROM v_transactions v JOIN accounts a ON a.id = v.account_id"
        f" WHERE substr(v.date, 1, 10) BETWEEN ? AND ? AND fold(v.category) NOT IN ({marks})"
        f" AND {cond}", (start.isoformat(), end.isoformat(), *excluded, arg)).fetchone()[0]
    return max(int(total), 0)
