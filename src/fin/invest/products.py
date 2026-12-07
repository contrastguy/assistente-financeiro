"""Do valor por classe ao que comprar: Tesouro (taxa do dia), ETF (fechamento da B3) ou critério de CDB.

O que não completa uma fração de título ou uma cota vai para o CDB: nenhum centavo some.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from fin.fmt import br_date, format_brl
from fin.invest import allocation as A
from fin.market.b3 import Quote
from fin.market.tesouro import TesouroRow

BANK = "Bradesco"
BROKER = "Corretora (Ágora, do Bradesco, ou a que você escolher)"
ETFS = {"acoes": ("BOVA11", "índice Ibovespa"),
        "exterior": ("ACWI11", "ações de vários países, índice MSCI ACWI"),
        "fii": ("XFIX11", "cesta de fundos imobiliários, índice IFIX")}
CDB_NAME = "CDB com liquidez diária"
_CDB_CRITERIA = ("a partir de 100% do CDI, de banco coberto pelo FGC; LCI/LCA servem se pagarem"
                 " pelo menos 85% do CDI e você puder esperar mais de 2 anos")


@dataclass(frozen=True)
class Line:
    product: str
    institution: str
    amount_cents: int
    quantity: float | None
    detail: str
    parts: dict[str, int]
    match: dict


def _years_ahead(maturity: str, today: date) -> float:
    return (date.fromisoformat(maturity) - today).days / 365.25


def pick_tesouro(rows: Sequence[TesouroRow], cls: str, today: date, horizon: int) -> TesouroRow | None:
    """Sem juros semestrais (reinvestir é trabalho). Selic: o mais curto a 2 anos ou mais. IPCA+ e
    prefixado: o vencimento mais perto do prazo do perfil (prefixado no máximo 5 anos)."""
    kind = {"pos": "Tesouro Selic", "ipca": "Tesouro IPCA+", "pre": "Tesouro Prefixado"}[cls]
    live = [r for r in rows if r.kind == kind and r.buy_pu and r.buy_pu > 0
            and r.buy_rate is not None and _years_ahead(r.maturity, today) >= 1]
    if not live:
        return None
    if cls == "pos":
        later = [r for r in live if _years_ahead(r.maturity, today) >= 2]
        return min(later or live, key=lambda r: r.maturity)
    years = A.HORIZON_YEARS[horizon]
    if cls == "pre":
        years = min(years, 5)
    return min(live, key=lambda r: abs(_years_ahead(r.maturity, today) - years))


def _rate(row: TesouroRow) -> str:
    value = f"{row.buy_rate:.2f}".replace(".", ",")
    if row.kind == "Tesouro Selic":
        return f"Selic + {value}% a.a."
    if row.kind == "Tesouro IPCA+":
        return f"IPCA + {value}% a.a."
    return f"{value}% a.a."


def _take(parts: dict[str, int], value: int) -> dict[str, int]:
    """Tira `value` centavos de `parts` (na ordem) e devolve o que tirou."""
    taken: dict[str, int] = {}
    for key in list(parts):
        if value <= 0:
            break
        got = min(parts[key], value)
        taken[key] = got
        parts[key] -= got
        value -= got
        if not parts[key]:
            del parts[key]
    return taken


def build(amounts: Mapping[str, int], rows: Sequence[TesouroRow], quotes: Mapping[str, Quote],
          today: date, horizon: int) -> tuple[list[Line], list[str]]:
    """`amounts`: destino -> centavos (como `allocation.split` devolve)."""
    by_class: dict[str, dict[str, int]] = {}
    for dest, cents in amounts.items():
        cls = "pos" if dest == "reserva" or dest.startswith("meta:") else dest
        by_class.setdefault(cls, {})[dest] = cents
    lines: list[Line] = []
    notes: list[str] = []
    rest: dict[str, int] = {}  # o que vai para o CDB

    def leftover(parts: dict[str, int]) -> None:
        for key, value in parts.items():
            rest[key] = rest.get(key, 0) + value

    for cls in A.CLASSES:
        parts = dict(by_class.get(cls, {}))
        if not parts:
            continue
        cents = sum(parts.values())
        if cls in ETFS:
            ticker, what = ETFS[cls]
            quote = quotes.get(ticker)
            if quote is None:
                notes.append(f"{A.LABELS[cls]}: sem cotação de {ticker} hoje; os"
                             f" {format_brl(cents)} ficaram no CDB.")
                leftover(parts)
                continue
            shares = cents // quote.close_cents
            if not shares:
                notes.append(f"{A.LABELS[cls]}: {format_brl(cents)} não compra 1 cota de {ticker}"
                             f" ({format_brl(quote.close_cents)}); ficou no CDB e os próximos"
                             " aportes compensam.")
                leftover(parts)
                continue
            value = shares * quote.close_cents
            used = _take(parts, value)
            leftover(parts)
            lines.append(Line(
                ticker, BROKER, value, float(shares),
                f"{shares} {'cota' if shares == 1 else 'cotas'} de {ticker} ({what}), fechamento de"
                f" {format_brl(quote.close_cents)} em {br_date(quote.date)}; o preço na hora muda",
                used, {"kind": "etf", "code": ticker}))
            continue
        row = pick_tesouro(rows, cls, today, horizon)
        unit = round(row.buy_pu * 1) if row else 0  # 1% do título, em centavos (PU * 0,01 * 100)
        if row is None or cents < unit:
            if row is not None and cls != "pos":
                notes.append(f"{A.LABELS[cls]}: {format_brl(cents)} não chega à fração mínima de"
                             f" {row.kind} ({format_brl(unit)}); ficou no CDB.")
            elif row is None:
                notes.append(f"{A.LABELS[cls]}: sem taxa do Tesouro hoje; ficou no CDB.")
            leftover(parts)
            continue
        fractions = cents // unit
        value = fractions * unit
        used = _take(parts, value)
        leftover(parts)
        year = row.maturity[:4]
        lines.append(Line(
            f"{row.kind} {year}", BANK, value, fractions / 100,
            f"{f'{fractions / 100:.2f}'.replace('.', ',')} título, {_rate(row)}, vence em"
            f" {br_date(row.maturity)} (taxa de {br_date(row.base_date)})", used,
            {"kind": "treasury", "word": row.kind.split()[-1].rstrip("+").lower(),
             "year": int(year)}))
    if rest:
        # dinheiro em CDB é pós-fixado: assim as classes que ficaram sem comprar continuam
        # "abaixo do alvo" e os próximos aportes compensam
        parts = {}
        for key, value in rest.items():
            dest = key if key == "reserva" or key.startswith("meta:") else "pos"
            parts[dest] = parts.get(dest, 0) + value
        lines.append(Line(CDB_NAME, BANK, sum(rest.values()), None, _CDB_CRITERIA, parts,
                          {"kind": "cdb"}))
    lines.sort(key=lambda line: line.institution != BANK)  # ordem do checklist
    return lines, notes
