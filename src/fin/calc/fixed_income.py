"""Produtos de renda fixa: crescimento mês a mês sob um cenário e retorno líquido.

Tudo em centavos (float por dentro, arredondado na saída). Preço em % do CDI, taxa do Tesouro da
fonte pública, impostos de `tax`. Tesouro IPCA+ e Prefixado são calculados LEVANDO ATÉ O
VENCIMENTO; vender antes tem marcação a mercado, que não é calculada aqui.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from fin.calc import tax
from fin.calc.scenarios import Scenario, monthly
from fin.market.tesouro import TesouroRow

DAYS_PER_MONTH = 365.25 / 12


def days_for(months: int) -> int:
    return round(months * DAYS_PER_MONTH)


def months_between(today: date, iso: str) -> int:
    return max(round((date.fromisoformat(iso) - today).days / DAYS_PER_MONTH), 1)


@dataclass(frozen=True)
class Outcome:
    name: str
    months: int
    amount_cents: int
    gross_cents: int
    iof_cents: int
    ir_cents: int
    custody_cents: int
    net_cents: int            # rendimento líquido (já sem imposto e custódia)
    net_aa: float             # taxa líquida equivalente a.a. (%)
    exempt: bool = False
    maturity: str | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    @property
    def final_cents(self) -> int:
        return self.amount_cents + self.net_cents


def _factor(scn: Scenario, months: int, per_month) -> float:
    f = 1.0
    for k in range(months):
        f *= 1 + per_month(scn.year_of[k])
    return f


def _outcome(name: str, amount_cents: int, months: int, factor: float, *, ir: bool, iof: bool,
             custody: float = 0.0, exempt: bool = False, maturity: str | None = None,
             notes: tuple[str, ...] = ()) -> Outcome:
    days = days_for(months)
    gross = amount_cents * (factor - 1)
    t = tax.net_yield(gross, days, ir=ir, iof=iof)
    net = t.net - custody
    net_aa = (((amount_cents + net) / amount_cents) ** (365 / days) - 1) * 100 if amount_cents > 0 else 0.0
    return Outcome(name, months, amount_cents, round(gross), round(t.iof), round(t.ir),
                   round(custody), round(net), net_aa, exempt, maturity, notes)


def poupanca(scn: Scenario, amount_cents: int, months: int) -> Outcome:
    f = _factor(scn, months, lambda y: tax.poupanca_monthly(scn.selic_aa[y], scn.tr_month_pct))
    return _outcome("Poupança", amount_cents, months, f, ir=False, iof=False, exempt=True,
                    notes=("sem IR e sem IOF; rende no aniversário do depósito (aqui, mês a mês)",))


def cdb(scn: Scenario, amount_cents: int, months: int, pct_cdi: float, *, example: bool) -> Outcome:
    f = _factor(scn, months, lambda y: pct_cdi / 100 * monthly(scn.cdi_aa(y)))
    tag = " (percentual de exemplo)" if example else ""
    return _outcome(f"CDB/RDB {pct_cdi:g}% do CDI{tag}", amount_cents, months, f, ir=True, iof=True)


def lci_lca(scn: Scenario, amount_cents: int, months: int, pct_cdi: float, *,
            example: bool) -> Outcome:
    f = _factor(scn, months, lambda y: pct_cdi / 100 * monthly(scn.cdi_aa(y)))
    notes = ["isenta de IR para pessoa física"]
    if days_for(months) < 90:
        notes.append("carência mínima usual de 90 dias: não dá para resgatar nesse prazo")
    tag = " (percentual de exemplo)" if example else ""
    return _outcome(f"LCI/LCA {pct_cdi:g}% do CDI{tag}", amount_cents, months, f, ir=False,
                    iof=False, exempt=True, notes=tuple(notes))


def tesouro_selic(scn: Scenario, amount_cents: int, months: int,
                  title: TesouroRow | None) -> Outcome:
    spread = (title.buy_rate or 0.0) if title else 0.0
    f = _factor(scn, months, lambda y: (1 + monthly(scn.selic_with(y))) * (1 + monthly(spread)) - 1)
    days = days_for(months)
    fee = tax.custody_fee_cents(amount_cents, days, selic=True)
    notes = [f"Selic + {spread:.2f}% a.a. (taxa de compra do título)".replace(".", ",")]
    if fee == 0:
        notes.append("custódia B3 zerada (até R$ 10 mil)")
    return _outcome("Tesouro Selic", amount_cents, months, f, ir=True, iof=True, custody=fee,
                    maturity=title.maturity if title else None, notes=tuple(notes))


def pick_title(titles: tuple[TesouroRow, ...], kind: str, today: date,
               months: int) -> TesouroRow | None:
    """Título do tipo com vencimento no prazo (o mais próximo igual ou depois); senão o mais longo."""
    pool = [t for t in titles if t.kind == kind and t.buy_rate is not None
            and months_between(today, t.maturity) >= 1 and t.maturity > today.isoformat()]
    if not pool:
        return None
    after = [t for t in pool if months_between(today, t.maturity) >= months]
    return min(after, key=lambda t: t.maturity) if after else max(pool, key=lambda t: t.maturity)


def tesouro_ipca(scn: Scenario, amount_cents: int, today: date, title: TesouroRow) -> Outcome:
    months = months_between(today, title.maturity)
    real = title.buy_rate or 0.0
    f = _factor(scn, months, lambda y: (1 + scn.ipca_m[y]) * (1 + monthly(real)) - 1)
    days = days_for(months)
    fee = tax.custody_fee_cents(amount_cents, days, selic=False)
    return _outcome(f"Tesouro IPCA+ {title.maturity[:4]}", amount_cents, months, f, ir=True,
                    iof=True, custody=fee, maturity=title.maturity,
                    notes=(f"IPCA + {real:.2f}% a.a. até o vencimento".replace(".", ","),))


def tesouro_pre(scn: Scenario, amount_cents: int, today: date, title: TesouroRow) -> Outcome:
    months = months_between(today, title.maturity)
    rate = title.buy_rate or 0.0
    f = _factor(scn, months, lambda y: monthly(rate))
    days = days_for(months)
    fee = tax.custody_fee_cents(amount_cents, days, selic=False)
    return _outcome(f"Tesouro Prefixado {title.maturity[:4]}", amount_cents, months, f, ir=True,
                    iof=True, custody=fee, maturity=title.maturity,
                    notes=(f"{rate:.2f}% a.a. fixos até o vencimento".replace(".", ","),))
