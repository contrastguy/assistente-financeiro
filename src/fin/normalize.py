"""Normalização de valores, datas e chaves vindos da Pluggy."""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

_TZ = ZoneInfo("America/Sao_Paulo")


def to_cents(value: float | str | int | None) -> int | None:
    if value is None:
        return None
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def local_date(iso: str) -> str:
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
