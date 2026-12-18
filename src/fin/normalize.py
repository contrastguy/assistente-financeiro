"""Normalização de valores, datas e chaves vindos da Pluggy."""
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

LOCAL_TZ = _TZ = ZoneInfo("America/Sao_Paulo")


def to_cents(value: float | str | int | None) -> int | None:
    if value is None:
        return None
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


# Meia-noite exata em UTC (ou sem fuso): a Pluggy usa esse formato para datas de calendário.
_MIDNIGHT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T00:00:00(\.0+)?(Z|\+00:00)?")


def local_date(iso: str) -> str:
    """Data local (America/Sao_Paulo) de um instante ISO.

    Meia-noite exata (`T00:00:00`, com ou sem `.000`, `Z` ou `+00:00`) é data de calendário:
    devolve a própria data, sem converter fuso (que a jogaria para o dia anterior).
    """
    if _MIDNIGHT_RE.fullmatch(iso):
        return date.fromisoformat(iso[:10]).isoformat()
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.date().isoformat()
    return dt.astimezone(_TZ).date().isoformat()


def signed_cents(amount: float | str | int, tx_type: str) -> int:
    cents = abs(to_cents(amount))
    kind = tx_type.upper()
    if kind == "DEBIT":
        return -cents
    if kind == "CREDIT":
        return cents
    raise ValueError(f"Tipo de transação desconhecido: {tx_type!r}")


def number_tail(number: str | None) -> str:
    return re.sub(r"\D", "", number or "")[-4:]


def fold(text: str | None) -> str:
    """Minúsculas sem acentos, para casar regras de categoria."""
    if text is None:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()
