"""Comparador de renda fixa pelo retorno líquido, e o retrospectivo da poupança."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

from fin.calc import fixed_income as fi
from fin.calc import rules, scenarios, tax
from fin.fmt import br_date, format_brl, pct
from fin.market import store
from fin.market.store import Snapshot

DEFAULT_CDB_PCT = 100.0
DEFAULT_LCI_PCT = 90.0
MAX_MONTHS = 120


@dataclass(frozen=True)
class Comparison:
    rows: list[fi.Outcome]
    amount_cents: int
    months: int
    scenario: scenarios.Scenario
    skipped: list[str]


def compare(snap: Snapshot, amount_cents: int, months: int, *, cdb_pct: float | None = None,
            lci_pct: float | None = None) -> Comparison:
    """Poupança, CDB, LCI/LCA e Tesouro (Selic, IPCA+, Prefixado) pelo retorno líquido."""
    today = snap.today
    titles = snap.tesouro
    picks = {k: fi.pick_title(titles, k, today, months)
             for k in ("Tesouro Selic", "Tesouro IPCA+", "Tesouro Prefixado")}
    horizon = max([months] + [fi.months_between(today, t.maturity) for k, t in picks.items()
                              if t is not None and k != "Tesouro Selic"])
    scn = scenarios.build(snap, horizon)
    rows = [fi.poupanca(scn, amount_cents, months),
            fi.cdb(scn, amount_cents, months, cdb_pct or DEFAULT_CDB_PCT, example=cdb_pct is None),
            fi.lci_lca(scn, amount_cents, months, lci_pct or DEFAULT_LCI_PCT, example=lci_pct is None)]
    skipped = []
    if picks["Tesouro Selic"]:
        rows.append(fi.tesouro_selic(scn, amount_cents, months, picks["Tesouro Selic"]))
    else:
        skipped.append("Tesouro Selic (sem título no cache)")
    for kind, fn in (("Tesouro IPCA+", fi.tesouro_ipca), ("Tesouro Prefixado", fi.tesouro_pre)):
        if picks[kind]:
            rows.append(fn(scn, amount_cents, today, picks[kind]))
        else:
            skipped.append(f"{kind} (sem título no cache)")
    rows.sort(key=lambda r: -r.net_aa)
    return Comparison(rows, amount_cents, months, scn, skipped)


def premises(snap: Snapshot, scn: scenarios.Scenario, keys: tuple[str, ...]) -> str:
    """Bloco "Premissas e fontes" anexado pelo código: cenário, regras com fonte, datas dos dados."""
    lines = ["Premissas e fontes:"]
    lines += ["- " + s for s in scenarios.assumptions(scn)]
    lines += [f"- {rules.DESCRIPTIONS[k].text} ({rules.DESCRIPTIONS[k].source})" for k in keys]
    dates = []
    if snap.cdi_aa:
        dates.append(f"CDI e Selic: BCB/SGS ({br_date(snap.cdi_aa.date)})")
    if snap.tesouro_date:
        dates.append(f"Tesouro: Tesouro Transparente ({br_date(snap.tesouro_date)})")
    if snap.focus_date:
        dates.append(f"Focus: BCB/Olinda ({br_date(snap.focus_date)})")
    if dates:
        lines.append("- Dados: " + "; ".join(dates) + ".")
    lines.append("- Projeção sobre o cenário base, não é previsão nem recomendação.")
    return "\n".join(lines)


def render(snap: Snapshot, c: Comparison) -> str:
    head = f"Comparação para {format_brl(c.amount_cents)} por {c.months} meses (valores líquidos):"
    lines = [head]
    for r in c.rows:
        when = "" if r.months == c.months else f" [vence em {r.months} meses]"
        lines.append(
            f"- {r.name}{when}: rende {format_brl(r.net_cents)} líquido, vira {format_brl(r.final_cents)}"
            f" ({pct(r.net_aa)} a.a. líquido; imposto {format_brl(r.iof_cents + r.ir_cents)}"
            f"{', custódia ' + format_brl(r.custody_cents) if r.custody_cents else ''})")
        for n in r.notes:
            lines.append(f"    · {n}")
    if c.skipped:
        lines.append("Sem dados para: " + "; ".join(c.skipped) + ".")
    lines.append("Tesouro IPCA+ e Prefixado levados até o vencimento (vender antes tem ganho ou"
                 " perda de marcação a mercado, não calculada). Fundo DI com come-cotas não entra:"
                 " depende da taxa e do prazo médio do fundo.")
    lines.append(premises(snap, c.scenario, ("ir", "iof", "poupanca", "lci_lca", "custodia")))
    return "\n".join(lines)


@dataclass(frozen=True)
class Retro:
    amount_cents: int
    months: int
    start: str
    end: str
    poupanca_cents: int
    cdb_net_cents: int
    selic_net_cents: int


def retro(conn: sqlite3.Connection, amount_cents: int, today: date, months: int = 12) -> Retro | None:
    """O que a poupança rendeu nos últimos `months` meses vs. CDB 100% do CDI e Tesouro Selic
    líquidos, com a Selic, a TR e o CDI que o BCB publicou. Histórico, não previsão. None se o
    cache não cobre o período."""
    start = today - timedelta(days=round(months * fi.DAYS_PER_MONTH))
    cdi = store.history(conn, "cdi_dia", start, today)
    selic_d = store.history(conn, "selic_dia", start, today)
    if len(cdi) < 0.8 * 21 * months or len(selic_d) < 0.8 * 21 * months:
        return None
    sel_meta = store.history(conn, "selic_meta", start - timedelta(days=45), today)
    trs = store.history(conn, "tr", start - timedelta(days=45), today)
    if not sel_meta or not trs:
        return None
    f_poup = 1.0
    for k in range(months):
        y, m = scenarios.add_months(start, k)
        first = date(y, m, 1).isoformat()
        selic = [p.value for p in sel_meta if p.date <= first]
        tr = [p.value for p in trs if p.date <= first]
        if not selic or not tr:
            return None
        f_poup *= 1 + tax.poupanca_monthly(selic[-1], tr[-1])
    f_cdi = f_sel = 1.0
    for p in cdi:
        f_cdi *= 1 + p.value / 100
    for p in selic_d:
        f_sel *= 1 + p.value / 100
    days = fi.days_for(months)
    sel_fee = tax.custody_fee_cents(amount_cents, days, selic=True)
    return Retro(amount_cents, months, start.isoformat(), today.isoformat(),
                 round(amount_cents * (f_poup - 1)),
                 round(tax.net_yield(amount_cents * (f_cdi - 1), days).net),
                 round(tax.net_yield(amount_cents * (f_sel - 1), days).net - sel_fee))


def render_retro(r: Retro) -> str:
    d = r.cdb_net_cents - r.poupanca_cents
    return (f"Retrospectivo de {br_date(r.start)} a {br_date(r.end)} para {format_brl(r.amount_cents)}"
            f" (histórico, não previsão):\n"
            f"- Poupança: rendeu {format_brl(r.poupanca_cents)}\n"
            f"- CDB 100% do CDI (líquido de IR): {format_brl(r.cdb_net_cents)}\n"
            f"- Tesouro Selic (líquido de IR e custódia): {format_brl(r.selic_net_cents)}\n"
            f"Diferença do CDB 100% do CDI para a poupança: {format_brl(d)}.\n"
            f"Fontes: BCB/SGS (CDI, Selic, TR; dados até {br_date(r.end)}); regras: "
            f"{rules.DESCRIPTIONS['poupanca'].source}; {rules.DESCRIPTIONS['ir'].source}.")
