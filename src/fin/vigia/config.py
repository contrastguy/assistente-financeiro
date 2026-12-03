"""Parâmetros do Vigia."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class VigiaConfig:
    outlier_factor: float = 3.0
    outlier_min_cents: int = 30_000
    outlier_urgent_cents: int = 100_000
    outlier_lookback_days: int = 180
    outlier_min_samples: int = 5
    dup_window_days: int = 3
    bill_days: int = 3
    sub_tolerance: float = 0.10
    recent_days: int = 40
    digest_hour: int = 20
    quiet_start: int = 22
    quiet_end: int = 7
    budget_auto_pct: int = 120  # orçamento automático: avisa a partir de 120%
    budget_manual_pct: int = 100  # ajuste manual: avisa a partir de 100%
    budget_min_cents: int = 10_000  # orçamento abaixo de R$100 não alerta
