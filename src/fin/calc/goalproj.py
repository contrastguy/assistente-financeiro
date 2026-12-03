"""Projeção das metas: aporte necessário e data provável, com faixas (Monte Carlo, reais de hoje).

A projeção principal usa o rendimento OBSERVADO das contas da meta. Ao lado, a mesma conta "se
esse dinheiro rendesse como" Tesouro Selic e CDB 100% do CDI: mostra a diferença em reais e em
meses sem escolher produto por ninguém.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date

from fin.calc import compare as cmp
from fin.calc import scenarios
from fin.calc.montecarlo import MAX_MONTHS, Paths, ProductSpec
from fin.fmt import format_brl, pct
from fin.market.store import Snapshot
from fin.organizer import goals as G

BAR = 10


@dataclass(frozen=True)
class SpecResult:
    label: str
    required: tuple[int, int, int] | None      # aporte/mês (otimista, base, pessimista), centavos
    reach: dict[float, int | None] | None      # chance -> meses até a meta, com o aporte planejado
    final: tuple[int, int, int] | None         # saldo no prazo com o aporte planejado (p10, p50, p90)


@dataclass(frozen=True)
class GoalProjection:
    goal: G.Goal
    saved_cents: int
    pct: int
    observed: G.ObservedYield
    deadline_months: int | None
    results: list[SpecResult]


def _selic_spread(snap: Snapshot) -> float:
    titles = [t for t in snap.tesouro if t.kind == "Tesouro Selic" and t.buy_rate is not None]
    return min(titles, key=lambda t: t.maturity).buy_rate if titles else 0.0


def specs(obs: G.ObservedYield, snap: Snapshot) -> list[ProductSpec]:
    return [ProductSpec("observed", annual=obs.annual_pct),
            ProductSpec("selic", spread=_selic_spread(snap), taxable=True),
            ProductSpec("cdi", pct=100.0, taxable=True)]


def project(conn: sqlite3.Connection, snap: Snapshot, goal: G.Goal, saved_cents: int, pct_done: int,
            today: date, cache: dict | None = None) -> GoalProjection:
    cache = {} if cache is None else cache
    obs = G.observed_yield(conn, goal.account_ids, today)
    n = max(G.deadline_months(goal.deadline, today), 1) if goal.deadline else None
    horizon = MAX_MONTHS
    scn = scenarios.build(snap, max(n or 1, horizon if goal.monthly_cents else 1))

    def paths(spec: ProductSpec, months: int) -> Paths:
        key = (spec, months, today)
        if key not in cache:
            cache[key] = Paths(scn, spec, months)
        return cache[key]

    results = []
    for spec in specs(obs, snap):
        label = spec.label() if spec.kind == "observed" else (
            "Tesouro Selic" if spec.kind == "selic" else "CDB 100% do CDI")
        required = reach = final = None
        if saved_cents >= goal.target_cents:
            required, reach = (0, 0, 0), {0.1: 0, 0.5: 0, 0.9: 0}
        else:
            if n is not None:
                required = tuple(round(v) for v in paths(spec, n).required_contribution(
                    saved_cents, goal.target_cents))
            if goal.monthly_cents:
                reach = paths(spec, MAX_MONTHS).reach_months(saved_cents, goal.monthly_cents,
                                                            goal.target_cents)
                if n is not None:
                    final = tuple(round(v) for v in paths(spec, n).percentiles(
                        saved_cents, goal.monthly_cents))
        results.append(SpecResult(label, required, reach, final))
    return GoalProjection(goal, saved_cents, pct_done, obs, n, results)


def _when(today: date, months: int | None) -> str:
    if months is None:
        return "mais de 30 anos"
    y, m = scenarios.add_months(today, months)
    return f"{m:02d}/{y}"


def _bar(pct_done: int) -> str:
    k = min(pct_done * BAR // 100, BAR)
    return "█" * k + "░" * (BAR - k)


def render_goal(p: GoalProjection, today: date, index: int) -> str:
    g = p.goal
    plan = f"; aporte planejado {format_brl(g.monthly_cents)}/mês" if g.monthly_cents else ""
    dl = f", prazo {g.deadline[5:]}/{g.deadline[:4]}" if g.deadline else ""
    lines = [f"{index}. {g.name}: {format_brl(p.saved_cents)} de {format_brl(g.target_cents)}"
             f" ({p.pct}%) {_bar(p.pct)}{dl}{plan}"]
    if p.saved_cents >= g.target_cents:
        lines.append("   Meta atingida com o saldo das contas dela.")
        return "\n".join(lines)
    obs = p.observed
    lines.append(f"   Rendimento observado nas contas: {format_brl(obs.monthly_cents)}/mês"
                 f" (≈ {pct(obs.annual_pct)} a.a. sobre o saldo disponível)")
    base = p.results[0]
    for r in p.results:
        head = "   " + ("Com o rendimento observado" if r is base else f"Se rendesse como {r.label}")
        parts = []
        if r.required is not None:
            o, b, pe = r.required
            parts.append(f"para chegar no prazo: base {format_brl(b)}/mês (otimista {format_brl(o)},"
                         f" pessimista {format_brl(pe)})")
            if r is not base:
                diff = base.required[1] - b
                parts[-1] += (f"; economiza {format_brl(diff)}/mês" if diff > 0
                              else f"; {format_brl(-diff)}/mês a mais")
        if r.reach is not None:
            o, b, pe = (r.reach[0.1], r.reach[0.5], r.reach[0.9])
            parts.append(f"com {format_brl(g.monthly_cents)}/mês chega em {_when(today, b)}"
                         f" (entre {_when(today, o)} e {_when(today, pe)})")
            if r is not base and base.reach[0.5] is not None and b is not None:
                parts[-1] += f"; {base.reach[0.5] - b} meses antes" if base.reach[0.5] > b else ""
        if parts:
            lines.append(head + ": " + "; ".join(parts) + ".")
    if g.deadline is None and g.monthly_cents is None:
        lines.append("   Sem prazo nem aporte definidos: diga um deles na conversa para eu projetar.")
    return "\n".join(lines)


def render_all(conn: sqlite3.Connection, snap: Snapshot | None, today: date) -> str:
    goals_ = G.list_goals(conn)
    if not goals_:
        return ("Você ainda não tem metas. Peça na conversa, por exemplo: \"quero juntar R$ 10 mil"
                " até junho de 2027 para uma viagem, usando a poupança\".")
    prog = G.progress(conn, today)
    out = ["Suas metas (por ordem de prioridade; valores em reais de hoje):"]
    scn = None
    cache: dict = {}
    try:
        if snap is None:
            raise scenarios.MissingMarketData("sem dados de mercado no cache")
        for i, goal in enumerate(goals_, 1):
            pr = prog[goal.id]
            proj = project(conn, snap, goal, pr.saved_cents, pr.pct, today, cache)
            out.append(render_goal(proj, today, i))
        scn = scenarios.build(snap, 12)
    except scenarios.MissingMarketData as err:
        out = [out[0]] + [f"{i}. {g.name}: {format_brl(prog[g.id].saved_cents)} de"
                          f" {format_brl(g.target_cents)} ({prog[g.id].pct}%) {_bar(prog[g.id].pct)}"
                          for i, g in enumerate(goals_, 1)]
        out.append(f"Não consegui projetar: {err}. Rode `fin mercado`.")
    if scn is not None:
        out.append(cmp.premises(snap, scn, ("ir",)))
        out.append("- Aportes no fim de cada mês, valendo o mesmo em reais de hoje; faixas: otimista"
                   " = 10% de chance, base = mediana, pessimista = 90% de chance de chegar; saldo"
                   " das contas descontado das faturas em aberto; rendimento observado = créditos"
                   " de rendimento dos 3 últimos meses completos.")
    return "\n".join(out)
