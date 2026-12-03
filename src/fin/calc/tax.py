"""IR regressivo, IOF regressivo, poupança e custódia. Funções puras sobre dias e valores."""
from __future__ import annotations

from dataclasses import dataclass

from fin.calc import rules


def ir_rate(days: int) -> float:
    """Alíquota do IR regressivo pelo prazo em dias corridos (até 180 -> 22,5%; mais de 720 -> 15%)."""
    for limit, rate in rules.IR_BRACKETS:
        if days <= limit:
            return rate
    return rules.IR_LAST


def iof_fraction(days: int) -> float:
    """Fração do rendimento cobrada de IOF no resgate após `days` dias (0 a partir do dia 30)."""
    if days >= 30:
        return 0.0
    return rules.IOF_PCT_BY_DAY[max(days, 1) - 1] / 100


@dataclass(frozen=True)
class NetYield:
    gross: float   # rendimento bruto
    iof: float
    ir: float
    net: float


def net_yield(gross: float, days: int, *, ir: bool = True, iof: bool = True) -> NetYield:
    """Rendimento líquido. O IOF sai primeiro; o IR incide sobre o que sobra. Prejuízo não paga imposto."""
    if gross <= 0:
        return NetYield(gross, 0.0, 0.0, gross)
    tax_iof = gross * iof_fraction(days) if iof else 0.0
    tax_ir = (gross - tax_iof) * ir_rate(days) if ir else 0.0
    return NetYield(gross, tax_iof, tax_ir, gross - tax_iof - tax_ir)


def poupanca_monthly(selic_aa: float, tr_month_pct: float) -> float:
    """Rendimento mensal da poupança (fração) com a Selic meta (% a.a.) e a TR do mês (%)."""
    tr = tr_month_pct / 100
    if selic_aa > rules.POUPANCA_SELIC_LIMIT:
        return (1 + tr) * (1 + rules.POUPANCA_FIXED_MONTHLY) - 1
    return (1 + tr) * (1 + rules.POUPANCA_SELIC_FRACTION * selic_aa / 12 / 100) - 1


def custody_fee_cents(balance_cents: float, days: int, *, selic: bool) -> float:
    """Custódia B3 rateada por dia; no Tesouro Selic só o que passa de R$ 10 mil."""
    base = max(balance_cents - rules.CUSTODY_SELIC_EXEMPT_CENTS, 0) if selic else balance_cents
    return base * rules.CUSTODY_B3_AA * days / 365
