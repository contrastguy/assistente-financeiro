"""Números do fechamento mensal (o "Relator"). Tudo é calculado aqui, em código; a IA só explica.

`compute` devolve um dict com tipos JSON (centavos `int`, textos, listas), que é guardado em
`monthly_reports.closing_json` e alimenta o texto, os gráficos e o texto de fatos da IA. Funções
daqui só leem o banco (sem commit).
"""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fin import queries
from fin.calc import emergency, installments
from fin.calc import rules as tax_rules
from fin.calc.scenarios import add_months
from fin.chat.mask import clean_description
from fin.normalize import fold
from fin.organizer import budget as bud
from fin.organizer import goals as G
from fin.vigia.config import VigiaConfig

_TZ = ZoneInfo("America/Sao_Paulo")
TOP_CATEGORIES = 8
TOP_EXPENSES = 8
SERIES_MONTHS = 6
RULES_STALE_DAYS = 90
MIN_DELTA_CENTS = 5_000   # variação de categoria só vira "destaque" acima de R$ 50 e 30%
MIN_DELTA_PCT = 30
_ALERT_ORDER = {"urgent": 0, "immediate": 1, "digest": 2}


def prev_month(month: str) -> str:
    y, m = int(month[:4]), int(month[5:7])
    return f"{y - 1:04d}-12" if m == 1 else f"{y:04d}-{m - 1:02d}"


def first_day(month: str) -> date:
    return date(int(month[:4]), int(month[5:7]), 1)


def last_day(month: str) -> date:
    y, m = add_months(first_day(month), 1)
    return date(y, m, 1) - timedelta(days=1)


def month_label(month: str) -> str:
    names = ("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
             "setembro", "outubro", "novembro", "dezembro")
    return f"{names[int(month[5:7]) - 1]}/{month[:4]}"


def _excluded_marks() -> tuple[str, list[str]]:
    folded = sorted({fold(c) for c in queries.EXCLUDED_FROM_SPENDING})
    return ",".join("?" * len(folded)), folded


def income_cents(conn: sqlite3.Connection, month: str) -> int:
    """Créditos em conta corrente/poupança (não cartão), sem transferência própria, fatura e
    investimento, só a parte do usuário (conta "não meu" não entra)."""
    marks, folded = _excluded_marks()
    row = conn.execute(f"""
        SELECT COALESCE(SUM(v.my_cents), 0) FROM v_transactions v
          JOIN accounts a ON a.id = v.account_id
         WHERE substr(v.date, 1, 7) = ? AND a.type <> 'CREDIT' AND v.amount_cents > 0
           AND fold(v.category) NOT IN ({marks})""", (month, *folded)).fetchone()
    return int(row[0])


def spent_cents(conn: sqlite3.Connection, month: str) -> int:
    return sum(r["total_cents"] for r in queries.spending(conn, month))


def _pct_change(now: int, before: int) -> int | None:
    return None if before <= 0 else round((now - before) * 100 / before)


def _categories(conn: sqlite3.Connection, month: str, prev: str) -> dict:
    rows = queries.spending(conn, month)
    before = {r["category"]: r["total_cents"] for r in queries.spending(conn, prev)}
    total = sum(r["total_cents"] for r in rows)
    items = [{"category": r["category"], "cents": r["total_cents"],
              "prev_cents": before.get(r["category"], 0),
              "delta_pct": _pct_change(r["total_cents"], before.get(r["category"], 0)),
              "share_pct": round(r["total_cents"] * 100 / total) if total else 0}
             for r in rows]
    top, rest = items[:TOP_CATEGORIES], items[TOP_CATEGORIES:]
    movers = [i for i in items
              if i["cents"] - i["prev_cents"] >= MIN_DELTA_CENTS
              and (i["delta_pct"] is None or i["delta_pct"] >= MIN_DELTA_PCT)]
    movers.sort(key=lambda i: -(i["cents"] - i["prev_cents"]))
    return {"top": top, "others_cents": sum(i["cents"] for i in rest),
            "others_count": len(rest), "movers": movers[:3]}


def _budget(conn: sqlite3.Connection, month: str, cfg: VigiaConfig) -> dict | None:
    """Orçamento do mês fechado, calculado como era no 1º dia dele (D4 do plano)."""
    status = bud.budget_status(conn, month, first_day(month))
    if not status.lines:
        return None
    lines = []
    for r in status.lines:
        limit = cfg.budget_manual_pct if r["source"] == "manual" else cfg.budget_auto_pct
        lines.append({**r, "over": r["budget_cents"] >= cfg.budget_min_cents and r["pct"] >= limit})
    lines.sort(key=lambda r: (-r["spent_cents"], r["category"]))
    return {"total_budget_cents": sum(r["budget_cents"] for r in lines),
            "total_spent_cents": sum(r["spent_cents"] for r in lines),
            "unbudgeted_cents": status.unbudgeted_cents,
            "lines": lines[:10], "over": [r["category"] for r in lines if r["over"]],
            "manual_count": sum(1 for r in lines if r["source"] == "manual")}


def _top_expenses(conn: sqlite3.Connection, month: str) -> list[dict]:
    marks, folded = _excluded_marks()
    labels = queries.account_labels(conn)
    rows = conn.execute(f"""
        SELECT v.date, v.description, v.my_cents, v.category, v.account_id
          FROM v_transactions v JOIN accounts a ON a.id = v.account_id
         WHERE substr(v.date, 1, 7) = ? AND v.my_cents < 0 AND fold(v.category) NOT IN ({marks})
         ORDER BY v.my_cents, v.date, v.id LIMIT ?""", (month, *folded, TOP_EXPENSES)).fetchall()
    return [{"date": r["date"][:10], "description": clean_description(r["description"], 50),
             "cents": -r["my_cents"], "category": r["category"],
             "account": labels.get(r["account_id"], "")} for r in rows]


def _cards(conn: sqlite3.Connection, month: str, today: date) -> dict:
    marks, folded = _excluded_marks()
    labels = queries.account_labels(conn)
    rows = conn.execute(f"""
        SELECT v.account_id, SUM(-v.my_cents) AS cents FROM v_transactions v
          JOIN accounts a ON a.id = v.account_id
         WHERE a.type = 'CREDIT' AND substr(v.date, 1, 7) = ? AND fold(v.category) NOT IN ({marks})
         GROUP BY v.account_id HAVING SUM(-v.my_cents) > 0 ORDER BY cents DESC""",
                        (month, *folded)).fetchall()
    bills = [{"account": b["account_name"], "due_date": b["due_date"][:10],
              "total_cents": b["total_cents"]} for b in queries.upcoming_bills(conn, today)]
    items = installments.active(conn, today)
    return {"spent": [{"account": labels.get(r["account_id"], ""), "cents": r["cents"]}
                      for r in rows],
            "bills": bills[:6],
            "installments": {
                "count": len(items), "per_month_cents": sum(i.amount_cents for i in items),
                "remaining_cents": sum(i.remaining_cents for i in items),
                "next_months": [{"month": m, "cents": c}
                                for m, c in installments.calendar(items, today)[:3]]}}


def _alerts(conn: sqlite3.Connection, month: str) -> dict:
    start = datetime.combine(first_day(month), datetime.min.time(), _TZ).astimezone(timezone.utc)
    end = datetime.combine(last_day(month) + timedelta(days=1), datetime.min.time(),
                           _TZ).astimezone(timezone.utc)
    rows = conn.execute(
        "SELECT rule, urgency, text FROM alerts WHERE created_at >= ? AND created_at < ?"
        " AND status NOT IN ('baseline', 'suppressed') ORDER BY id",
        (start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"))).fetchall()
    by_rule: dict[str, int] = {}
    for r in rows:
        by_rule[r["rule"]] = by_rule.get(r["rule"], 0) + 1
    # connection e budget já aparecem em outras seções; o resto vira destaque
    featured = [r for r in rows if r["rule"] not in ("budget", "connection")]
    featured.sort(key=lambda r: _ALERT_ORDER.get(r["urgency"], 3))
    return {"by_rule": by_rule, "total": len(rows),
            "featured": [clean_description(r["text"], 140) for r in featured[:6]]}


def _previous_report(conn: sqlite3.Connection, month: str) -> dict | None:
    import json
    row = conn.execute("SELECT closing_json FROM monthly_reports WHERE month < ?"
                       " ORDER BY month DESC LIMIT 1", (month,)).fetchone()
    try:
        return json.loads(row[0]) if row else None
    except ValueError:
        return None


def _goals(conn: sqlite3.Connection, today: date, month: str) -> list[dict]:
    goals = G.list_goals(conn)
    if not goals:
        return []
    prog = G.progress(conn, today)
    prev = _previous_report(conn, month)
    before = {g["name"]: g["saved_cents"] for g in (prev or {}).get("goals", [])}
    return [{"name": g.name, "target_cents": g.target_cents, "saved_cents": prog[g.id].saved_cents,
             "pct": prog[g.id].pct, "deadline": g.deadline,
             "delta_cents": (prog[g.id].saved_cents - before[g.name]) if g.name in before else None}
            for g in goals]


def _reserve(conn: sqlite3.Connection, today: date) -> dict | None:
    e = emergency.compute(conn, today)
    if e is None:
        return None
    return {"covered_months": round(e.covered_months, 1), "liquid_cents": e.liquid_cents,
            "cost_cents": e.cost_cents, "target_months": e.target_months, "gap_cents": e.gap_cents}


def _data_quality(conn: sqlite3.Connection, month: str, total_spent: int, today: date) -> dict:
    items = [r for r in queries.status(conn) if r["item_id"] in
             {i for (i,) in conn.execute("SELECT id FROM items WHERE active = 1")}]
    problems = [f"{r['connector_name']}: {r['health_level']}" for r in items
                if r["health_level"] != "OK"]
    syncs = [r["last_ok_sync"] for r in items if r["last_ok_sync"]]
    uncategorized = next((r["total_cents"] for r in queries.spending(conn, month)
                          if fold(r["category"]) == fold("Sem categoria")), 0)
    checked = datetime.strptime(tax_rules.CHECKED_AT, "%d/%m/%Y").date()
    stale = (today - checked).days
    return {"last_sync": max(syncs) if syncs else None, "problems": problems,
            "uncategorized_cents": uncategorized,
            "rules_checked_at": tax_rules.CHECKED_AT,
            "rules_stale": stale > RULES_STALE_DAYS, "rules_age_days": stale}


def compute(conn: sqlite3.Connection, month: str, today: date,
            cfg: VigiaConfig = VigiaConfig()) -> dict:
    """Fechamento de `month` ('AAAA-MM'). Mês atual vira parcial (`partial` e `through`)."""
    prev = prev_month(month)
    partial = month >= today.strftime("%Y-%m")
    inc, out = income_cents(conn, month), spent_cents(conn, month)
    inc_prev, out_prev = income_cents(conn, prev), spent_cents(conn, prev)
    series = []
    m = month
    for _ in range(SERIES_MONTHS):
        series.append({"month": m, "income_cents": income_cents(conn, m),
                       "spent_cents": spent_cents(conn, m)})
        m = prev_month(m)
    series.reverse()
    return {
        "version": 1, "month": month, "label": month_label(month), "partial": partial,
        "through": today.isoformat() if partial else last_day(month).isoformat(),
        "generated_on": today.isoformat(),
        "flow": {"income_cents": inc, "spent_cents": out, "net_cents": inc - out,
                 "prev_month": prev, "prev_income_cents": inc_prev, "prev_spent_cents": out_prev,
                 "spent_delta_pct": _pct_change(out, out_prev), "series": series},
        "categories": _categories(conn, month, prev),
        "budget": _budget(conn, month, cfg),
        "top_expenses": _top_expenses(conn, month),
        "cards": _cards(conn, month, today),
        "alerts": _alerts(conn, month),
        "goals": _goals(conn, today, month),
        "reserve": _reserve(conn, today),
        "quality": _data_quality(conn, month, out, today),
    }


def has_data(conn: sqlite3.Connection, month: str) -> bool:
    """O mês tem alguma transação? (sem isso não há o que fechar)"""
    return conn.execute("SELECT 1 FROM transactions WHERE substr(date, 1, 7) = ? LIMIT 1",
                        (month,)).fetchone() is not None
