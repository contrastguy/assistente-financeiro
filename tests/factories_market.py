"""Snapshot de mercado de mentira (exemplo), para os testes do Calculista."""
from __future__ import annotations

from datetime import date

from fin.market.store import Point, Snapshot
from fin.market.tesouro import TesouroRow

TODAY = date(2026, 12, 2)


def snap(**over) -> Snapshot:
    base = dict(
        today=TODAY, cdi_aa=Point("2026-12-01", 13.65), selic=Point("2026-12-02", 13.75),
        tr_month=Point("2026-12-01", 0.1705), ipca_last=Point("2026-10-01", 0.14),
        ipca_12m=5.0, ipca_ytd=4.0, ipca_ytd_months=10,
        focus_selic={2026: (13.75, 0.03), 2027: (13.0, 0.76), 2028: (11.25, 1.06)},
        focus_ipca={2026: (5.0, 0.14), 2027: (4.5, 0.6), 2028: (4.0, 0.5)},
        focus_date="2026-11-27",
        tesouro=(
            TesouroRow("Tesouro Selic", "2029-03-01", "2026-12-01", 0.06, 0.07, 20389.92, 20374.91),
            TesouroRow("Tesouro IPCA+", "2029-05-15", "2026-12-01", 7.5, 7.6, 2500.0, 2490.0),
            TesouroRow("Tesouro IPCA+", "2035-05-15", "2026-12-01", 7.9, 8.0, 2100.0, 2050.0),
            TesouroRow("Tesouro Prefixado", "2029-01-01", "2026-12-01", 13.2, 13.3, 700.0, 690.0),
            TesouroRow("Tesouro Prefixado", "2031-01-01", "2026-12-01", 13.4, 13.5, 500.0, 490.0),
        ),
        tesouro_date="2026-12-01", fetched={"sgs": "2026-12-02T12:00:00+00:00"})
    base.update(over)
    return Snapshot(**base)
