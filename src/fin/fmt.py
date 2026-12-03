"""Formatação em português do Brasil (dinheiro e datas)."""
from __future__ import annotations

from datetime import date


def format_brl(cents: int | None) -> str:
    """Centavos em formato BR: 123456 -> 'R$ 1.234,56'; negativo -> '-R$ 1.234,56'.

    None (valor que a Pluggy não informou) -> '-'.
    """
    if cents is None:
        return "-"
    sign = "-" if cents < 0 else ""
    reais, cent = divmod(abs(cents), 100)
    return f"{sign}R$ {reais:,}".replace(",", ".") + f",{cent:02d}"


def br_date(iso: str | None) -> str:
    """'2026-11-10' -> '10/11/2026'; None -> '-'."""
    return date.fromisoformat(iso[:10]).strftime("%d/%m/%Y") if iso else "-"


def pct(value: float | None, digits: int = 2) -> str:
    """13.654 -> '13,65%'; None -> '-'."""
    return "-" if value is None else f"{value:.{digits}f}".replace(".", ",") + "%"
