"""Simulador "e se": o mesmo dinheiro em dois planos, em 5/10/20 anos, em reais de hoje com faixas."""
from __future__ import annotations

from dataclasses import dataclass

from fin.calc import compare as cmp
from fin.calc import scenarios
from fin.calc.goalproj import _selic_spread
from fin.calc.montecarlo import MAX_MONTHS, Paths, ProductSpec
from fin.fmt import format_brl
from fin.market.store import Snapshot

PRODUCTS = ("poupanca", "tesouro_selic", "cdb", "lci")
DEFAULT_YEARS = (5, 10, 20)
EXAMPLE_PCT = {"cdb": 100.0, "lci": 90.0}


@dataclass(frozen=True)
class Plan:
    label: str
    principal_cents: int
    monthly_cents: int
    spec: ProductSpec


@dataclass(frozen=True)
class Row:
    years: int
    a: tuple[int, int, int]    # p10, mediana, p90 (centavos, reais de hoje)
    b: tuple[int, int, int]


def product_spec(snap: Snapshot, key: str, pct: float | None = None) -> tuple[ProductSpec, str]:
    """(especificação, nome para o usuário). pct só vale para cdb e lci."""
    if key == "poupanca":
        return ProductSpec("poupanca"), "poupança"
    if key == "tesouro_selic":
        return ProductSpec("selic", spread=_selic_spread(snap), taxable=True), "Tesouro Selic"
    if key == "cdb":
        p = pct or EXAMPLE_PCT["cdb"]
        return (ProductSpec("cdi", pct=p, taxable=True),
                f"CDB {p:g}% do CDI" + ("" if pct else " (percentual de exemplo)"))
    if key == "lci":
        p = pct or EXAMPLE_PCT["lci"]
        return (ProductSpec("cdi", pct=p, taxable=False),
                f"LCI/LCA {p:g}% do CDI" + ("" if pct else " (percentual de exemplo)"))
    raise ValueError("produto desconhecido")


def run(snap: Snapshot, a: Plan, b: Plan, years: tuple[int, ...] = DEFAULT_YEARS) -> list[Row]:
    years = tuple(sorted(set(years)))
    if not years or years[0] < 1 or years[-1] * 12 > MAX_MONTHS:
        raise ValueError("horizonte de 1 a 30 anos")
    top = years[-1] * 12
    scn = scenarios.build(snap, top)
    cache: dict[ProductSpec, Paths] = {}

    def paths(spec: ProductSpec) -> Paths:
        if spec not in cache:
            cache[spec] = Paths(scn, spec, top)
        return cache[spec]

    rows = []
    for y in years:
        pa = paths(a.spec).percentiles(a.principal_cents, a.monthly_cents, y * 12)
        pb = paths(b.spec).percentiles(b.principal_cents, b.monthly_cents, y * 12)
        rows.append(Row(y, tuple(round(v) for v in pa), tuple(round(v) for v in pb)))
    return rows


def render(snap: Snapshot, title: str, a: Plan, b: Plan, rows: list[Row],
           notes: list[str] | None = None) -> str:
    lines = [f"E se {title}? (valores em reais de hoje; faixa = otimista/pessimista)"]
    for p, tag in ((a, "Como está"), (b, "E se")):
        lines.append(f"- {tag}: {p.label}"
                     f" (início {format_brl(p.principal_cents)}, aporte {format_brl(p.monthly_cents)}/mês)")
    for r in rows:
        diff = r.b[1] - r.a[1]
        sign = "+" if diff >= 0 else "-"
        lines.append(
            f"Em {r.years} anos: como está {format_brl(r.a[1])} (de {format_brl(r.a[0])} a"
            f" {format_brl(r.a[2])}); e se {format_brl(r.b[1])} (de {format_brl(r.b[0])} a"
            f" {format_brl(r.b[2])}); diferença na mediana {sign}{format_brl(abs(diff))}")
    lines += notes or []
    scn = scenarios.build(snap, max(r.years for r in rows) * 12)
    keys = ["ir"] + (["poupanca"] if "poupança" in (a.label + b.label).lower() else [])
    lines.append(cmp.premises(snap, scn, tuple(keys)))
    lines.append("- Aportes no fim de cada mês, mesmo valor em reais de hoje; faixas por Monte Carlo"
                 " (2000 trajetórias); custódia B3 do Tesouro não entra nas projeções.")
    return "\n".join(lines)

