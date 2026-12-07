"""Alocação-alvo por perfil e divisão de um aporte (rebalanceia sem vender).

Os percentuais são parâmetros de projeto (ver o plano da E7), não otimização nem backtest.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence

CLASSES = ("pos", "ipca", "pre", "fii", "acoes", "exterior")
LABELS = {"reserva": "Reserva de emergência", "pos": "Pós-fixado", "ipca": "IPCA+",
          "pre": "Prefixado", "fii": "Fundos imobiliários", "acoes": "Ações Brasil",
          "exterior": "Exterior", "outros": "Outros"}
RISK = ("fii", "acoes", "exterior")
TARGETS = {
    "conservador": {"pos": 60, "ipca": 30, "pre": 10, "fii": 0, "acoes": 0, "exterior": 0},
    "moderado": {"pos": 35, "ipca": 30, "pre": 10, "fii": 10, "acoes": 10, "exterior": 5},
    "arrojado": {"pos": 15, "ipca": 25, "pre": 5, "fii": 15, "acoes": 25, "exterior": 15},
}
RISK_CAP_MID_HORIZON = 20
HORIZON_YEARS = (2, 4, 8, 15)  # prazo típico de cada resposta, para escolher vencimento
SHORT_GOAL_MONTHS = 24


def target(level: str, horizon: int, exclude: Collection[str] = ()) -> dict[str, int]:
    """Percentual por classe (soma 100). `horizon` é a resposta 0–3 da pergunta de prazo."""
    t = dict(TARGETS[level])
    if horizon == 0:
        t = {c: 100 if c == "pos" else 0 for c in CLASSES}
    elif horizon == 1:
        risk = sum(t[c] for c in RISK)
        if risk > RISK_CAP_MID_HORIZON:
            kept = _proportional(RISK_CAP_MID_HORIZON, {c: t[c] for c in RISK})
            t.update({c: kept.get(c, 0) for c in RISK})
            t["pos"] += risk - RISK_CAP_MID_HORIZON
    for c in exclude:
        if c != "pos" and c in t:
            t["pos"] += t[c]
            t[c] = 0
    return {c: t[c] for c in CLASSES}


def _proportional(total: int, weights: Mapping[str, float]) -> dict[str, int]:
    """Divide `total` inteiro na proporção dos pesos, sem perder unidade (maiores restos)."""
    positive = {k: w for k, w in weights.items() if w > 0}
    whole = sum(positive.values())
    if total <= 0 or whole <= 0:
        return {}
    raw = {k: total * w / whole for k, w in positive.items()}
    out = {k: int(v) for k, v in raw.items()}
    for k in sorted(raw, key=lambda k: raw[k] - out[k], reverse=True)[: total - sum(out.values())]:
        out[k] += 1
    return {k: v for k, v in out.items() if v}


def split(amount: int, holdings: Mapping[str, int], targets: Mapping[str, int],
          reserve_gap: int, goals: Sequence[tuple[str, int]]) -> dict[str, int]:
    """Centavos por destino: "reserva", "meta:<nome>" e classes. A soma é sempre `amount`."""
    out: dict[str, int] = {}
    left = amount
    take = min(left, max(reserve_gap, 0))
    if take:
        out["reserva"] = take
        left -= take
    for name, need in goals:
        take = min(left, max(need, 0))
        if take:
            out[f"meta:{name}"] = take
            left -= take
    if not left:
        return out
    total = sum(holdings.get(c, 0) for c in CLASSES) + left
    deficit = {c: max(targets[c] * total / 100 - holdings.get(c, 0), 0) for c in CLASSES}
    out.update(_proportional(left, deficit))
    return out
