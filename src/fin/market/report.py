"""Texto dos dados de mercado, sempre com a fonte e a data de cada número.

É a única fonte dos números de mercado que o usuário e a IA enxergam: o código escreve, a IA só
repete (ver chat/context.py).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fin.fmt import br_date, pct
from fin.market.store import Snapshot

STALE_AFTER = timedelta(days=3)
USED_KINDS = ("Tesouro Selic", "Tesouro IPCA+", "Tesouro Prefixado")
_MONTHS = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]


def _month(iso: str) -> str:
    return f"{_MONTHS[int(iso[5:7]) - 1]}/{iso[:4]}"


def stale_note(snap: Snapshot, now_utc: datetime) -> str | None:
    """Aviso se algum dado foi buscado há mais de 3 dias (ou nunca)."""
    if not snap.fetched:
        return "Ainda não busquei dados de mercado (rode `fin mercado`)."
    oldest = min(datetime.fromisoformat(v) for v in snap.fetched.values())
    if now_utc - oldest > STALE_AFTER:
        local = oldest.astimezone(timezone(timedelta(hours=-3)))
        return (f"⚠️ Dados de mercado desatualizados: a última busca completa foi em "
                f"{local:%d/%m/%Y}.")
    return None


def market_lines(snap: Snapshot) -> list[str]:
    out = []
    if snap.cdi_aa:
        out.append(f"CDI: {pct(snap.cdi_aa.value)} a.a. (BCB/SGS, {br_date(snap.cdi_aa.date)})")
    if snap.selic:
        out.append(f"Selic meta: {pct(snap.selic.value)} a.a. (BCB/SGS, {br_date(snap.selic.date)})")
    if snap.ipca_last:
        extra = f"; acumulado em 12 meses {pct(snap.ipca_12m)}" if snap.ipca_12m is not None else ""
        out.append(f"IPCA: {pct(snap.ipca_last.value)} em {_month(snap.ipca_last.date)}{extra}"
                   " (BCB/SGS)")
    if snap.tr_month:
        out.append(f"TR: {pct(snap.tr_month.value, 4)} no mês iniciado em"
                   f" {br_date(snap.tr_month.date)} (BCB/SGS)")
    if snap.focus_date:
        for name, data in (("Selic", snap.focus_selic), ("IPCA", snap.focus_ipca)):
            if data:
                parts = [f"{y}: {pct(m)}" for y, (m, _sd) in sorted(data.items())]
                tail = " de fim de ano" if name == "Selic" else " no ano"
                out.append(f"Focus, {name}{tail} (mediana, pesquisa de {br_date(snap.focus_date)}): "
                           + "; ".join(parts) + " (BCB/Olinda)")
    if snap.tesouro:
        by_kind: dict[str, list[str]] = {}
        for r in snap.tesouro:
            by_kind.setdefault(r.kind, []).append(
                f"{r.maturity[:4]}: {pct(r.buy_rate)}" if r.buy_rate is not None else r.maturity[:4])
        for kind, items in sorted(by_kind.items()):
            if kind not in USED_KINDS:  # só os títulos que o comparador usa
                continue
            out.append(f"{kind} (taxa de compra a.a. por vencimento; Tesouro Transparente,"
                       f" base {br_date(snap.tesouro_date)}): " + "; ".join(items[:8]))
    return out


def market_text(snap: Snapshot, now_utc: datetime) -> str:
    lines = market_lines(snap)
    if not lines:
        return "Sem dados de mercado no cache. Rode `fin mercado`."
    note = stale_note(snap, now_utc)
    return "\n".join(lines + ([note] if note else []))
