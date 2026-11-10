"""Normalização de descrições de lançamentos."""
from __future__ import annotations

import re

from fin.normalize import fold


def short_desc(desc: str) -> str:
    """Colapsa espaços/quebras de linha e corta em 80 caracteres (com reticências)."""
    s = " ".join((desc or "").split())
    return s if len(s) <= 80 else s[:79] + "…"


def merchant_key(desc: str) -> str:
    """Chave estável do estabelecimento: sem acento/caixa, sem 'docto', sem tokens com dígitos."""
    s = fold(desc)
    s = s.split(" - docto", 1)[0]
    s = " ".join(t for t in s.split() if not any(c.isdigit() for c in t))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())
