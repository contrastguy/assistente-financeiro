"""Banco Central: séries do SGS e expectativas do Focus (Olinda). Só busca e parse, sem banco."""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

Http = Callable[[str], bytes]

SGS_SERIES = {
    "cdi_aa": 4389,       # CDI anualizado base 252 (% a.a.)
    "cdi_dia": 12,        # CDI diário (% a.d.)
    "selic_dia": 11,      # Selic over diária (% a.d.)
    "selic_meta": 432,    # meta Selic definida pelo Copom (% a.a.)
    "ipca_mensal": 433,   # IPCA variação mensal (%)
    "tr": 226,            # TR (% no período, com data fim)
}
SGS_DAYS = {"cdi_aa": 400, "cdi_dia": 400, "selic_dia": 400, "selic_meta": 400, "ipca_mensal": 800, "tr": 400}
FOCUS_BASE = ("https://olinda.bcb.gov.br/olinda/servico/Expectativas/versao/v1/odata/"
              "ExpectativasMercadoAnuais")
FOCUS_INDICATORS = ("IPCA", "Selic")


@dataclass(frozen=True)
class SgsPoint:
    date: str            # AAAA-MM-DD
    value: float
    end_date: str | None = None


@dataclass(frozen=True)
class FocusPoint:
    indicator: str
    ref_year: int
    data_date: str
    median: float
    stddev: float | None


def _br_to_iso(text: str) -> str:
    d, m, y = text.split("/")
    return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"


def sgs_url(code: int, since: date, until: date) -> str:
    # `ultimos/N` só aceita N <= 99: o intervalo por datas serve para 1-2 anos de série
    return (f"https://api.bcb.gov.br/dados/serie/bcdata.sgs.{code}/dados?formato=json"
            f"&dataInicial={since:%d/%m/%Y}&dataFinal={until:%d/%m/%Y}")


def fetch_sgs(http: Http, series: str, today: date) -> list[SgsPoint]:
    url = sgs_url(SGS_SERIES[series], today - timedelta(days=SGS_DAYS[series]), today)
    return parse_sgs(http(url))


def parse_sgs(raw: bytes | str) -> list[SgsPoint]:
    """[{data:'dd/mm/aaaa', valor:'13.65', dataFim?}] -> pontos. Linha ruim é ignorada; uma
    resposta que não é lista (erro da API) levanta ValueError."""
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("resposta do SGS inesperada")
    out = []
    for row in data:
        try:
            end = _br_to_iso(row["dataFim"]) if row.get("dataFim") else None
            out.append(SgsPoint(_br_to_iso(row["data"]), float(row["valor"]), end))
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    return out


def focus_url(indicator: str, since: date) -> str:
    # %20 e ' literais: o Olinda recusa o aspas codificado (%27) por --data-urlencode/httpx params
    return (f"{FOCUS_BASE}?$top=100&$filter=Indicador%20eq%20'{indicator}'"
            f"%20and%20Data%20ge%20'{since.isoformat()}'&$orderby=Data%20desc&$format=json")


def fetch_focus(http: Http, today: date) -> list[FocusPoint]:
    out: list[FocusPoint] = []
    for indicator in FOCUS_INDICATORS:
        out.extend(parse_focus(http(focus_url(indicator, today - timedelta(days=45))), indicator))
    return out


def parse_focus(raw: bytes | str, indicator: str) -> list[FocusPoint]:
    """Só a pesquisa mais recente (maior Data) do indicador, uma linha por ano de referência.
    `baseCalculo` 0 é a base padrão do Focus (últimos 30 dias); outras bases são ignoradas."""
    body = json.loads(raw)
    rows = body.get("value") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        raise ValueError("resposta do Focus inesperada")
    good = []
    for r in rows:
        try:
            if r.get("Indicador") != indicator or r.get("baseCalculo", 0) not in (0, None):
                continue
            good.append((str(r["Data"]), int(r["DataReferencia"]), float(r["Mediana"]),
                         None if r.get("DesvioPadrao") is None else float(r["DesvioPadrao"])))
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    if not good:
        return []
    newest = max(g[0] for g in good)
    return [FocusPoint(indicator, y, d, med, sd) for d, y, med, sd in good if d == newest]
