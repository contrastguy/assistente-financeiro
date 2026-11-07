"""Avaliação da saúde da conexão (item) com a Pluggy."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

from fin.normalize import local_date

RENEW_HINT = "Renove o consentimento: veja docs/dia-1.md#renovacao"
_BAD_STATUS = {"LOGIN_ERROR", "OUTDATED", "WAITING_USER_INPUT"}
WARN_DAYS = 30
STALE_DAYS = 3  # lastUpdatedAt mais velho que isso vira AVISO


@dataclass(frozen=True)
class Health:
    level: Literal["OK", "AVISO", "ERRO"]
    message: str


def evaluate_health(item: dict, today: date) -> Health:
    name = (item.get("connector") or {}).get("name") or "Conector"
    status = item.get("status")
    code = (item.get("error") or {}).get("code")
    consent = item.get("consentExpiresAt")
    days = (date.fromisoformat(local_date(consent)) - today).days if consent else None

    problems: list[str] = []
    if code:
        problems.append(f"erro {code}")
    if status in _BAD_STATUS:
        problems.append(f"status {status}")
    expired = days is not None and days < 0
    if expired:
        problems.append("consentimento vencido")
    if problems:
        msg = f"{name}: {', '.join(problems)}."
        if expired or (code and code.startswith("USER_AUTHORIZATION")):
            msg += f" {RENEW_HINT}"
        return Health("ERRO", msg)
    warnings: list[str] = []
    if consent is None:
        warnings.append("data de validade do consentimento desconhecida")
    elif days <= WARN_DAYS:
        warnings.append(f"consentimento vence em {days} {'dia' if days == 1 else 'dias'}")
    updated = item.get("lastUpdatedAt")
    stale = (today - date.fromisoformat(local_date(updated))).days if updated else None
    if stale is not None and stale > STALE_DAYS:
        warnings.append(f"dados não atualizados pelo banco há {stale} dias")
    if warnings:
        msg = f"{name}: {'; '.join(warnings)}."
        if consent is not None and days <= WARN_DAYS:
            msg += f" {RENEW_HINT}"
        return Health("AVISO", msg)
    return Health("OK", f"{name}: conexão OK.")
