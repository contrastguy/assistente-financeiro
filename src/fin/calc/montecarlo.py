"""Monte Carlo mensal em reais de hoje (stdlib, semente fixa: mesma pergunta, mesmo número).

Cada trajetória sorteia, por ano, um choque na Selic e outro no IPCA (normais com o desvio-padrão do
Focus, com piso; ver `scenarios`). O retorno real do mês é (1 + retorno nominal) / (1 + IPCA) - 1.
Aportes entram no FIM de cada mês e valem o mesmo em reais de hoje (acompanham a inflação).

O saldo final é LINEAR no aporte: final = P*A + C*B para cada trajetória (A = crescimento do
principal, B = crescimento acumulado dos aportes). Por isso o aporte necessário para uma chance
de sucesso é um quantil exato dos C_i, sem bisseção. O IR regressivo (se houver) incide sobre o
ganho no fim: líquido = (1-t)*(P*A + C*B) + t*(P + C*n).
"""
from __future__ import annotations

import random
import zlib
from dataclasses import dataclass

from fin.calc import fixed_income as fi
from fin.calc import tax
from fin.calc.scenarios import Scenario, monthly
from fin.fmt import pct

SIMS = 2000
MAX_MONTHS = 360


@dataclass(frozen=True)
class ProductSpec:
    """kind: observed (taxa fixa, % a.a. nominal em `annual`), cdi (pct do CDI), selic (Tesouro
    Selic + spread), poupanca. `taxable`: IR regressivo no fim."""
    kind: str
    pct: float = 100.0
    annual: float = 0.0
    spread: float = 0.0
    taxable: bool = False

    def label(self) -> str:
        return {"observed": f"rendimento observado ({pct(self.annual)} a.a.)",
                "cdi": f"CDB {self.pct:g}% do CDI", "selic": "Tesouro Selic",
                "poupanca": "poupança"}[self.kind]


def _nominal_month(scn: Scenario, spec: ProductSpec, year: int, shock: float) -> float:
    if spec.kind == "observed":
        return monthly(spec.annual)
    if spec.kind == "cdi":
        return spec.pct / 100 * monthly(scn.cdi_aa(year, shock))
    if spec.kind == "selic":
        return (1 + monthly(scn.selic_with(year, shock))) * (1 + monthly(spec.spread)) - 1
    return tax.poupanca_monthly(scn.selic_with(year, shock), scn.tr_month_pct)


def _seed(scn: Scenario, spec: ProductSpec, months: int) -> int:
    key = repr((scn.today.isoformat(), months, spec, round(scn.selic_now, 4), round(scn.cdi_now, 4),
                sorted((y, round(v, 4)) for y, v in scn.selic_aa.items()),
                sorted((y, round(v, 6)) for y, v in scn.ipca_m.items())))
    return zlib.crc32(key.encode())


def _quantile(values: list[float], q: float) -> float:
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    pos = q * (len(s) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


class Paths:
    """Fatores de crescimento REAL mês a mês de todas as trajetórias."""

    def __init__(self, scn: Scenario, spec: ProductSpec, months: int, *, sims: int = SIMS,
                 shocks: bool = True, seed: int | None = None):
        if not 1 <= months <= MAX_MONTHS:
            raise ValueError("prazo fora de 1 a 360 meses")
        self.spec, self.months = spec, months
        rng = random.Random(_seed(scn, spec, months) if seed is None else seed)
        self.sims = sims if shocks else 1
        years = sorted(set(scn.year_of[:months]))
        self.growth: list[list[float]] = []
        for _ in range(self.sims):
            z_sel = {y: (rng.gauss(0, 1) * scn.sd_selic[y] if shocks else 0.0) for y in years}
            z_ipc = {y: (rng.gauss(0, 1) * scn.sd_ipca[y] if shocks else 0.0) for y in years}
            row = []
            for k in range(months):
                y = scn.year_of[k]
                nominal = _nominal_month(scn, spec, y, z_sel[y])
                annual_ipca = max(((1 + scn.ipca_m[y]) ** 12 - 1) * 100 + z_ipc[y], -5.0)
                row.append((1 + nominal) / (1 + monthly(annual_ipca)))
            self.growth.append(row)
        self.a: list[float] = []
        self.b: list[float] = []
        for row in self.growth:
            suffix, acc = 1.0, 0.0
            for g in reversed(row):
                acc += suffix
                suffix *= g
            self.a.append(suffix)
            self.b.append(acc)

    def _ir(self, n: int) -> float:
        return tax.ir_rate(fi.days_for(n)) if self.spec.taxable else 0.0

    def finals(self, principal: float, contribution: float, n: int | None = None) -> list[float]:
        """Saldo final líquido (reais de hoje) de cada trajetória no mês `n` (padrão: o prazo todo)."""
        n = self.months if n is None else n
        if n == self.months:
            a, b = self.a, self.b
        else:
            a, b = zip(*[self._ab(row, n) for row in self.growth])
        t = self._ir(n)
        return [(1 - t) * (principal * ai + contribution * bi) + t * (principal + contribution * n)
                for ai, bi in zip(a, b)]

    @staticmethod
    def _ab(row: list[float], n: int) -> tuple[float, float]:
        suffix, acc = 1.0, 0.0
        for g in reversed(row[:n]):
            acc += suffix
            suffix *= g
        return suffix, acc

    def percentiles(self, principal: float, contribution: float, n: int | None = None) -> tuple[float, float, float]:
        f = self.finals(principal, contribution, n)
        return _quantile(f, 0.10), _quantile(f, 0.50), _quantile(f, 0.90)

    def required_contribution(self, principal: float, target: float) -> tuple[float, float, float]:
        """Aporte mensal (reais de hoje) para chegar a `target` no prazo: (otimista, base,
        pessimista) = com chance de 10%, 50% e 90%. Nunca negativo."""
        n, t = self.months, self._ir(self.months)
        need = []
        for ai, bi in zip(self.a, self.b):
            denom = (1 - t) * bi + t * n
            need.append(max((target - (1 - t) * principal * ai - t * principal) / denom, 0.0))
        return _quantile(need, 0.10), _quantile(need, 0.50), _quantile(need, 0.90)

    def reach_months(self, principal: float, contribution: float, target: float,
                     chances: tuple[float, ...] = (0.10, 0.50, 0.90)) -> dict[float, int | None]:
        """Para cada `chance` (0,10 = otimista; 0,50 = base; 0,90 = pessimista: só conta quando
        há 90% de certeza), o primeiro mês em que a fração das trajetórias que já tem `target`
        chega a essa chance. None se não chega dentro do prazo simulado."""
        out: dict[float, int | None] = {c: None for c in chances}
        if principal >= target:
            return {c: 0 for c in chances}
        bal = [principal] * self.sims
        for m in range(1, self.months + 1):
            bal = [b * row[m - 1] + contribution for b, row in zip(bal, self.growth)]
            t = self._ir(m)
            keep = t * (principal + contribution * m)
            hits = sum(1 for v in bal if (1 - t) * v + keep >= target) / len(bal)
            for c in chances:
                if out[c] is None and hits >= c:
                    out[c] = m
            if all(v is not None for v in out.values()):
                break
        return out

    def fan(self, principal: float, contribution: float,
            points: int = 24) -> list[tuple[int, float, float, float]]:
        """(mês, p10, p50, p90) do saldo líquido em `points` marcos, para o gráfico."""
        step = max(self.months // points, 1)
        marks = set(range(step, self.months + 1, step)) | {self.months}
        bal = [principal] * self.sims
        out = []
        for m in range(1, self.months + 1):
            bal = [b * row[m - 1] + contribution for b, row in zip(bal, self.growth)]
            if m in marks:
                t = self._ir(m)
                keep = t * (principal + contribution * m)
                net = [(1 - t) * v + keep for v in bal]
                out.append((m, _quantile(net, 0.10), _quantile(net, 0.50), _quantile(net, 0.90)))
        return out
