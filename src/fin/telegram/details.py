"""Detalhes de uma resposta, guardados na memória do bot para o botão "Ver detalhes".

O texto fica só em memória (limitado e com prazo): nada vai para o banco nem para o botão, que leva
só um código curto (`dt:<código>`). Depois de reiniciar o bot o código some e o botão avisa.
"""
from __future__ import annotations

import secrets
import time

TTL_SECONDS = 24 * 3600
MAX_ITEMS = 100
PREFIX = "dt:"

_STORE: dict[str, tuple[float, str]] = {}


def put(text: str, now: float | None = None) -> str:
    """Guarda `text` e devolve o `callback_data` do botão."""
    now = time.time() if now is None else now
    for key in [k for k, (t, _) in _STORE.items() if now - t > TTL_SECONDS]:
        del _STORE[key]
    while len(_STORE) >= MAX_ITEMS:
        del _STORE[min(_STORE, key=lambda k: _STORE[k][0])]
    token = secrets.token_hex(4)
    _STORE[token] = (now, text)
    return PREFIX + token


def get(data: str, now: float | None = None) -> str | None:
    """Texto do botão `dt:<código>`; None se expirou ou nunca existiu."""
    now = time.time() if now is None else now
    item = _STORE.get(data[len(PREFIX):])
    if item is None or now - item[0] > TTL_SECONDS:
        return None
    return item[1]


def clear() -> None:
    _STORE.clear()
