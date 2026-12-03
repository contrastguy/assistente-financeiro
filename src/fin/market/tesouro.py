"""Tesouro Transparente: CSV de preços e taxas do Tesouro Direto (só a última data-base)."""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass


URL = ("https://www.tesourotransparente.gov.br/ckan/dataset/df56aa42-484a-4a59-8184-7676580c81e3/"
       "resource/796d2059-14e9-44e3-80c9-2d9e30b405c1/download/precotaxatesourodireto.csv")
_COLUMNS = ("Tipo Titulo", "Data Vencimento", "Data Base", "Taxa Compra Manha",
            "Taxa Venda Manha", "PU Compra Manha", "PU Venda Manha")


@dataclass(frozen=True)
class TesouroRow:
    kind: str
    maturity: str   # AAAA-MM-DD
    base_date: str
    buy_rate: float | None
    sell_rate: float | None
    buy_pu: float | None
    sell_pu: float | None


def _date(text: str) -> str:
    d, m, y = text.strip().split("/")
    return f"{int(y):04d}-{int(m):02d}-{int(d):02d}"


def _num(text: str) -> float | None:
    text = (text or "").strip()
    return float(text.replace(".", "").replace(",", ".")) if text else None


def parse_csv(raw: bytes | str) -> list[TesouroRow]:
    """Linhas da data-base mais recente. Linha ruim é ignorada; sem as colunas esperadas
    levanta ValueError (o formato mudou)."""
    text = raw.decode("utf-8-sig", errors="replace") if isinstance(raw, bytes) else raw
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    if reader.fieldnames is None or any(c not in reader.fieldnames for c in _COLUMNS):
        raise ValueError("formato do CSV do Tesouro mudou")
    rows: list[TesouroRow] = []
    for r in reader:
        try:
            rows.append(TesouroRow(
                r["Tipo Titulo"].strip(), _date(r["Data Vencimento"]), _date(r["Data Base"]),
                _num(r["Taxa Compra Manha"]), _num(r["Taxa Venda Manha"]),
                _num(r["PU Compra Manha"]), _num(r["PU Venda Manha"])))
        except (KeyError, ValueError, AttributeError, TypeError):
            continue
    if not rows:
        return []
    newest = max(r.base_date for r in rows)
    return [r for r in rows if r.base_date == newest]


def fetch(http) -> list[TesouroRow]:
    return parse_csv(http(URL))


