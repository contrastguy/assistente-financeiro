"""Regras do Vigia. Só leem o banco e devolvem candidatos; quem grava/enfileira é o runner."""
from __future__ import annotations

import sqlite3
import statistics
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from fin.fmt import br_date, format_brl
from fin.normalize import fold
from fin.queries import _VISIBLE, EXCLUDED_FROM_SPENDING, renewal_warnings
from fin.vigia.config import VigiaConfig
from fin.vigia.merchant import merchant_key, short_desc

_EXCLUDED_FOLDED = sorted({fold(c) for c in EXCLUDED_FROM_SPENDING})


@dataclass(frozen=True)
class Candidate:
    key: str
    rule: str
    target: str
    urgency: Literal["urgent", "immediate", "digest"]
    text: str
    silenceable: bool = True


def _week(today: date) -> str:
    iso = today.isocalendar()
    return f"{iso[0]}-{iso[1]}"


def _ddmm(iso: str) -> str:
    return br_date(iso)[:5]


def item_accounts_label(conn: sqlite3.Connection, item_id: str) -> str:
    """Nomes distintos das contas do item (ordem de id), ou o nome do conector se não houver."""
    names: list[str] = []
    for (n,) in conn.execute("SELECT name FROM accounts WHERE item_id = ? ORDER BY id",
                             (item_id,)):
        if n not in names:
            names.append(n)
    if names:
        return " / ".join(names)
    row = conn.execute("SELECT connector_name FROM items WHERE id = ?", (item_id,)).fetchone()
    return row[0] if row else item_id


def rule_connection(conn, today: date, cfg: VigiaConfig, since: date | None) -> list[Candidate]:
    out: list[Candidate] = []
    items = conn.execute(
        "SELECT id, health_level, health_message FROM items WHERE active = 1"
        " AND health_level IN ('ERRO', 'AVISO') ORDER BY id").fetchall()
    for r in items:
        text = (f"⚠️ Conexão com o banco ({item_accounts_label(conn, r['id'])}):"
                f" {r['health_message']}")
        if r["health_level"] == "ERRO":
            out.append(Candidate(f"conn:{r['id']}:{today.isoformat()}", "connection",
                                 f"item:{r['id']}", "urgent", text, silenceable=False))
        else:
            out.append(Candidate(f"connwarn:{r['id']}:{_week(today)}", "connection",
                                 f"item:{r['id']}", "immediate", text, silenceable=False))
    for w in renewal_warnings(conn, today):
        out.append(Candidate(f"renew:{w['account_id']}:{_week(today)}", "connection",
                             f"account:{w['account_id']}", "immediate",
                             "⚠️ " + w["message"], silenceable=False))
    return out


def rule_bill_due(conn, today: date, cfg: VigiaConfig, since: date | None) -> list[Candidate]:
    rows = conn.execute(f"""
        SELECT b.pluggy_bill_id, b.account_id, b.due_date, b.total_cents, a.name
          FROM bills b JOIN accounts a ON a.id = b.account_id
         WHERE b.total_cents > 0 AND b.due_date >= ? AND b.due_date <= ? AND {_VISIBLE}
         ORDER BY b.due_date, b.pluggy_bill_id""",
        (today.isoformat(), (today + timedelta(days=cfg.bill_days)).isoformat())).fetchall()
    out = []
    for r in rows:
        n = (date.fromisoformat(r["due_date"][:10]) - today).days
        when = "hoje" if n == 0 else "amanhã" if n == 1 else f"em {n} dias"
        out.append(Candidate(
            f"bill:{r['pluggy_bill_id']}", "bill_due", f"account:{r['account_id']}", "immediate",
            f"💳 Fatura {r['name']} vence {br_date(r['due_date'])} ({when}):"
            f" {format_brl(r['total_cents'])}"))
    return out


def _spending_rows(conn, where: str) -> list[sqlite3.Row]:
    marks = ",".join("?" * len(_EXCLUDED_FOLDED))
    return conn.execute(f"""
        SELECT v.id, v.account_id, v.date, v.description, v.amount_cents, v.status,
               v.total_installments, v.category, a.name AS account_name
          FROM v_transactions v JOIN accounts a ON a.id = v.account_id
         WHERE {_VISIBLE} AND fold(v.category) NOT IN ({marks}) AND {where}
         ORDER BY v.date, v.id""", tuple(_EXCLUDED_FOLDED)).fetchall()


def rule_duplicate(conn, today: date, cfg: VigiaConfig, since: date | None) -> list[Candidate]:
    rows = _spending_rows(
        conn, "v.status = 'POSTED' AND v.amount_cents < 0"
              " AND (v.total_installments IS NULL OR v.total_installments <= 1)")
    groups: dict[tuple, list[sqlite3.Row]] = {}
    for r in rows:
        groups.setdefault((r["account_id"], r["amount_cents"], fold(r["description"])),
                          []).append(r)
    out = []
    for g in groups.values():
        for i, a in enumerate(g):
            for b in g[i + 1:]:
                da, db = date.fromisoformat(a["date"][:10]), date.fromisoformat(b["date"][:10])
                if abs((db - da).days) > cfg.dup_window_days:
                    continue
                if since is not None and max(da, db) < since:
                    continue
                lo, hi = sorted((a, b), key=lambda r: r["id"])
                first, second = sorted((a, b), key=lambda r: (r["date"], r["id"]))
                out.append(Candidate(
                    f"dup:{lo['id']}:{hi['id']}", "duplicate",
                    f"merchant:{merchant_key(a['description'])}", "immediate",
                    f"🔁 Cobrança repetida? {short_desc(a['description'])}"
                    f" {format_brl(abs(a['amount_cents']))} em {a['account_name']},"
                    f" dias {_ddmm(first['date'])} e {_ddmm(second['date'])}"))
    out.sort(key=lambda c: c.key)
    return out


def rule_outlier(conn, today: date, cfg: VigiaConfig, since: date | None) -> list[Candidate]:
    rows = _spending_rows(conn, "v.amount_cents < 0")
    by_cat: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        by_cat.setdefault(r["category"], []).append(r)
    out = []
    for cat, txs in by_cat.items():
        for t in txs:
            if since is not None and t["date"][:10] < since.isoformat():
                continue
            amount = abs(t["amount_cents"])
            if amount <= cfg.outlier_min_cents:
                continue
            lo = (date.fromisoformat(t["date"][:10])
                  - timedelta(days=cfg.outlier_lookback_days)).isoformat()
            sample = [abs(s["amount_cents"]) for s in txs
                      if lo <= s["date"][:10] < t["date"][:10]]
            if len(sample) < cfg.outlier_min_samples:
                continue
            median = int(statistics.median(sample))
            if amount <= cfg.outlier_factor * median:
                continue
            urgency = "immediate" if amount > cfg.outlier_urgent_cents else "digest"
            out.append(Candidate(
                f"out:{t['id']}", "outlier", f"category:{cat}", urgency,
                f"📈 Gasto acima do normal: {short_desc(t['description'])} {format_brl(amount)}"
                f" em {cat} ({t['account_name']}, {_ddmm(t['date'])})."
                f" Normal nessa categoria: ~{format_brl(median)}"))
    out.sort(key=lambda c: c.key)
    return out
