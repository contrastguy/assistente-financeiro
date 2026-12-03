"""Cenário de juros e inflação mês a mês a partir do Focus (e do que o BCB já publicou).

Base = mediana do Focus. Selic de cada ano = média entre o fim do ano anterior e o fim do ano
(o ano corrente parte da meta atual); depois do último ano do Focus repete o último. IPCA do ano
corrente desconta o que já foi publicado; CDI = Selic menos o spread de hoje. A dispersão do
Focus (desvio-padrão entre os analistas) serve de medida de incerteza, com piso: é uma aproximação
declarada nas premissas, não uma previsão de erro.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from fin.fmt import br_date, pct
from fin.market.store import Snapshot

MIN_SD_SELIC = 0.5   # p.p. — chamada minha: o Focus de curto prazo tem dispersão quase nula
MIN_SD_IPCA = 0.5    # p.p.


class MissingMarketData(Exception):
    """Faltam dados de mercado no cache (a mensagem diz quais)."""


def monthly(annual_pct: float) -> float:
    """Taxa anual em % -> taxa mensal equivalente (fração)."""
    return (1 + annual_pct / 100) ** (1 / 12) - 1


def add_months(d: date, k: int) -> tuple[int, int]:
    n = d.year * 12 + d.month - 1 + k
    return n // 12, n % 12 + 1


@dataclass(frozen=True)
class Scenario:
    today: date
    months: int
    year_of: tuple[int, ...]            # ano civil de cada mês projetado (índice 0 = 1º mês)
    selic_aa: dict[int, float]          # ano -> Selic média, % a.a.
    ipca_m: dict[int, float]            # ano -> IPCA mensal (fração) nos meses projetados do ano
    sd_selic: dict[int, float]
    sd_ipca: dict[int, float]
    ipca_year: dict[int, float]         # IPCA anual do Focus (só para mostrar nas premissas)
    spread: float                       # Selic - CDI de hoje, p.p.
    tr_month_pct: float
    selic_now: float
    cdi_now: float
    focus_date: str | None
    has_focus: bool

    def cdi_aa(self, year: int, shock: float = 0.0) -> float:
        return max(self.selic_aa[year] + shock - self.spread, 0.0)

    def selic_with(self, year: int, shock: float = 0.0) -> float:
        return max(self.selic_aa[year] + shock, 0.0)


def build(snap: Snapshot, months: int) -> Scenario:
    missing = [n for n, v in (("Selic", snap.selic), ("CDI", snap.cdi_aa), ("TR", snap.tr_month),
                              ("IPCA", snap.ipca_last)) if v is None]
    if missing:
        raise MissingMarketData("faltam dados de mercado no cache: " + ", ".join(missing))
    today = snap.today
    years = sorted({add_months(today, k)[0] for k in range(max(months, 1))})
    end = {y: m for y, (m, _sd) in snap.focus_selic.items()}
    sd_sel = {y: (sd if sd is not None else 0.0) for y, (_m, sd) in snap.focus_selic.items()}
    ipca = {y: m for y, (m, _sd) in snap.focus_ipca.items()}
    sd_ip = {y: (sd if sd is not None else 0.0) for y, (_m, sd) in snap.focus_ipca.items()}

    def carry(table: dict[int, float], y: int, default: float) -> float:
        if y in table:
            return table[y]
        known = [k for k in table if k <= y]
        return table[max(known)] if known else (table[min(table)] if table else default)

    selic_avg, sel_sd, ipca_mth, ip_sd, ipca_show = {}, {}, {}, {}, {}
    prev_end = snap.selic.value
    for y in range(today.year, max(years) + 1):
        this_end = carry(end, y, snap.selic.value)
        selic_avg[y] = (prev_end + this_end) / 2
        prev_end = this_end
        sel_sd[y] = max(carry(sd_sel, y, 0.0), MIN_SD_SELIC)
        ip_sd[y] = max(carry(sd_ip, y, 0.0), MIN_SD_IPCA)
        if ipca:
            annual = carry(ipca, y, 0.0)
            ipca_show[y] = annual
            if y == today.year and snap.ipca_ytd is not None and snap.ipca_ytd_months < 12:
                left = 12 - snap.ipca_ytd_months
                ratio = (1 + annual / 100) / (1 + snap.ipca_ytd / 100)
                ipca_mth[y] = ratio ** (1 / left) - 1 if ratio > 0 else monthly(annual)
            else:
                ipca_mth[y] = monthly(annual)
        elif snap.ipca_12m is not None:
            ipca_mth[y] = monthly(snap.ipca_12m)
            ipca_show[y] = snap.ipca_12m
        else:
            raise MissingMarketData("faltam dados de mercado no cache: IPCA esperado")
    return Scenario(
        today=today, months=months,
        year_of=tuple(add_months(today, k)[0] for k in range(months)),
        selic_aa=selic_avg, ipca_m=ipca_mth, sd_selic=sel_sd, sd_ipca=ip_sd, ipca_year=ipca_show,
        spread=max(snap.selic.value - snap.cdi_aa.value, 0.0), tr_month_pct=snap.tr_month.value,
        selic_now=snap.selic.value, cdi_now=snap.cdi_aa.value, focus_date=snap.focus_date,
        has_focus=bool(snap.focus_selic and snap.focus_ipca))


def assumptions(scn: Scenario) -> list[str]:
    """Premissas do cenário em texto (anexadas pelo código a qualquer resposta que as use)."""
    years = sorted(scn.selic_aa)
    sel = ", ".join(f"{y}: {pct(scn.selic_aa[y])}" for y in years[:4])
    ipca = ", ".join(f"{y}: {pct(scn.ipca_year[y])}" for y in years[:4])
    src = (f"mediana do Focus de {br_date(scn.focus_date)}" if scn.has_focus
           else "Selic e IPCA constantes nos valores de hoje (sem Focus no cache)")
    return [
        f"Cenário base: {src}.",
        f"Selic média por ano (% a.a.): {sel}.",
        f"IPCA por ano ({'Focus' if scn.has_focus else 'últimos 12 meses'}; no ano corrente os meses já publicados entram): {ipca}.",
        f"CDI = Selic menos {pct(scn.spread)} p.p. (diferença de hoje); TR constante em"
        f" {pct(scn.tr_month_pct, 4)} ao mês.",
    ]
