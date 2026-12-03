"""Regras do Vigia. Só leem o banco e devolvem candidatos; quem grava/enfileira é o runner."""
from __future__ import annotations

import sqlite3
import statistics
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

from fin.fmt import br_date, format_brl
from fin.normalize import fold
from fin.organizer import watch
from fin.organizer.budget import budget_status
from fin.queries import _NOT_EXCLUDED, _VISIBLE, EXCLUDED_FROM_SPENDING, renewal_warnings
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


_NEEDS_USER = "Coleta não executada."  # sufixo da mensagem de reautenticação (sync.py)


def _unconfirmed_transient_failure(conn, item_id: str) -> bool:
    """True se o ERRO do item é uma 1ª falha passageira de coleta (rede, API fora do ar).

    Só a falha de coleta (sync_runs.ok = 0) que NÃO pede ação do usuário é "passageira": o
    alerta urgente espera a 2ª falha seguida. Sem histórico de sync_runs, ou com ERRO
    informado pela própria Pluggy (última coleta ok), vale o estado atual: avisa.
    """
    runs = conn.execute(
        "SELECT ok, message FROM sync_runs WHERE item_id = ? ORDER BY id DESC LIMIT 2",
        (item_id,)).fetchall()
    if not runs or runs[0]["ok"] or runs[0]["message"].endswith(_NEEDS_USER):
        return False
    return len(runs) < 2 or bool(runs[1]["ok"])


def rule_connection(conn, today: date, cfg: VigiaConfig, since: date | None) -> list[Candidate]:
    out: list[Candidate] = []
    items = conn.execute(
        "SELECT id, health_level, health_message FROM items WHERE active = 1"
        " AND health_level IN ('ERRO', 'AVISO') ORDER BY id").fetchall()
    for r in items:
        if r["health_level"] == "ERRO" and _unconfirmed_transient_failure(conn, r["id"]):
            continue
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
           AND {_NOT_EXCLUDED}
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
         WHERE {_VISIBLE} AND {_NOT_EXCLUDED} AND v.weight_pct > 0
           AND fold(v.category) NOT IN ({marks}) AND {where}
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
            # PENDING ganha outro id ao postar (o sync apaga e insere): só POSTED é candidato
            if t["status"] != "POSTED":
                continue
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


def _month_key(iso: str) -> str:
    return iso[:7]


def _next_month(ym: str) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    return f"{y + 1}-01" if m == 12 else f"{y}-{m + 1:02d}"


def recurrences(conn, today: date, cfg: VigiaConfig) -> list[dict]:
    """Estabelecimentos com cobrança em dois meses-calendário consecutivos de valor parecido.

    O par de meses só conta se em cada um dos dois houver EXATAMENTE uma cobrança do
    estabelecimento e as duas ficarem dentro de ±sub_tolerance: assim mercado e Uber
    (várias por mês) não viram assinatura.
    """
    rows = _spending_rows(
        conn, "v.amount_cents < 0"
              " AND (v.total_installments IS NULL OR v.total_installments <= 1)")
    by_key: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        key = merchant_key(r["description"])
        if key:
            by_key.setdefault(key, []).append(r)
    cutoff = (today - timedelta(days=365)).isoformat()
    out = []
    for key, txs in by_key.items():
        by_month: dict[str, list[int]] = {}
        for t in txs:
            by_month.setdefault(_month_key(t["date"]), []).append(abs(t["amount_cents"]))
        pair = None
        for ym in sorted(by_month):
            cur, nxt = by_month[ym], by_month.get(_next_month(ym), [])
            if len(cur) != 1 or len(nxt) != 1:
                continue
            (a,), (b,) = cur, nxt
            if abs(a - b) <= cfg.sub_tolerance * max(a, b):
                pair = (ym, _next_month(ym))
                break
        if pair is None:
            continue
        last = txs[-1]  # _spending_rows ordena por data, id
        out.append({
            "merchant": key,
            "label": short_desc(last["description"]),
            "monthly_cents": int(statistics.median(abs(t["amount_cents"]) for t in txs[-3:])),
            "annual_cents": sum(abs(t["amount_cents"]) for t in txs if t["date"][:10] >= cutoff),
            "last_date": last["date"],
            "first_pair": pair,
        })
    out.sort(key=lambda r: (-r["annual_cents"], r["merchant"]))
    return out


def rule_new_subscription(conn, today: date, cfg: VigiaConfig,
                          since: date | None) -> list[Candidate]:
    out = []
    for r in recurrences(conn, today, cfg):
        if since is not None and r["last_date"][:10] < since.isoformat():
            continue
        out.append(Candidate(
            f"sub:{r['merchant']}", "subscription", f"merchant:{r['merchant']}", "digest",
            f"🆕 Assinatura nova? {r['label']} ~{format_brl(r['monthly_cents'])}/mês"))
    return out


_FEE_CATEGORIES = {fold(c) for c in (
    "Bank fees", "Late payment and overdraft costs", "Interests charged",
    "Tax on financial operations")}


def rule_fees(conn, today: date, cfg: VigiaConfig, since: date | None) -> list[Candidate]:
    out = []
    for r in _spending_rows(conn, "v.status = 'POSTED' AND v.amount_cents < 0"):
        if fold(r["category"]) not in _FEE_CATEGORIES:
            continue
        if since is not None and r["date"][:10] < since.isoformat():
            continue
        out.append(Candidate(
            f"fee:{r['id']}", "fee", f"category:{r['category']}", "digest",
            f"🏦 Tarifa/juros/IOF: {short_desc(r['description'])}"
            f" {format_brl(abs(r['amount_cents']))} ({r['account_name']}, {_ddmm(r['date'])})"))
    return out


_REFUND_EXCLUDED = sorted({fold("Transfer - Internal"), fold("Transfers")})


def rule_refund_without_purchase(conn, today: date, cfg: VigiaConfig,
                                 since: date | None) -> list[Candidate]:
    credits = [r for r in _spending_rows(
                   conn, "v.status = 'POSTED' AND v.amount_cents > 0 AND a.type = 'CREDIT'")
               if fold(r["category"]) not in _REFUND_EXCLUDED]
    if not credits:
        return []
    purchases = _spending_rows(conn, "v.amount_cents < 0")
    out = []
    for c in credits:
        if since is not None and c["date"][:10] < since.isoformat():
            continue
        key = merchant_key(c["description"])
        day = date.fromisoformat(c["date"][:10])
        lo = (day - timedelta(days=90)).isoformat()
        if any(p["account_id"] == c["account_id"] and p["amount_cents"] == -c["amount_cents"]
               and lo <= p["date"][:10] <= c["date"][:10]
               and merchant_key(p["description"]) == key for p in purchases):
            continue
        out.append(Candidate(
            f"ref:{c['id']}", "refund", f"merchant:{key}", "digest",
            f"↩️ Crédito sem compra correspondente: {short_desc(c['description'])}"
            f" {format_brl(c['amount_cents'])} ({c['account_name']}, {_ddmm(c['date'])})"))
    return out


def rule_budget(conn, today: date, cfg: VigiaConfig, since: date | None) -> list[Candidate]:
    """Categoria que passou do orçamento no mês: 120% se automático, 100% se ajuste manual."""
    month = today.strftime("%Y-%m")
    out = []
    for r in budget_status(conn, month, today).lines:
        limit = cfg.budget_manual_pct if r["source"] == "manual" else cfg.budget_auto_pct
        if r["budget_cents"] < cfg.budget_min_cents or r["pct"] < limit:
            continue
        out.append(Candidate(
            f"budget:{fold(r['category'])}:{month}", "budget", f"category:{r['category']}",
            "digest",
            f"💸 {r['category']} está em {r['pct']}% do orçamento do mês"
            f" ({format_brl(r['spent_cents'])} de {format_brl(r['budget_cents'])})"))
    return out


def rule_watch(conn, today: date, cfg: VigiaConfig, since: date | None) -> list[Candidate]:
    """Vigias criados pelo usuário no chat: avisa uma vez por período em que o limite estourou."""
    out = []
    for r in watch.list_rules(conn):
        spent = watch.spent_cents(conn, r, today)
        if spent < r.limit_cents:
            continue
        _, _, period_key = watch.period_bounds(today, r.period)
        out.append(Candidate(
            f"watch:{r.id}:{period_key}", "watch", f"watch:{r.id}", "immediate",
            f"🔔 {watch.label(r)}: {format_brl(spent)} {watch.period_text(r.period)}"
            f" (seu limite: {format_brl(r.limit_cents)}). /vigias para ajustar.",
            silenceable=False))  # o botão "não avisar" seria o /vigias (remover)
    return out


ALL_RULES: tuple = (rule_connection, rule_bill_due, rule_duplicate, rule_outlier,
                    rule_new_subscription, rule_fees, rule_refund_without_purchase,
                    rule_budget, rule_watch)
