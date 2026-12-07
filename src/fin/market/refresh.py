"""Atualização diária do cache de mercado.

Busca tudo primeiro (rede) e só depois grava; falha de uma fonte não derruba as outras e o cache
antigo continua valendo. Quem chama commita (e não segura escrita pendente durante a rede).
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone

import httpx

from fin.market import b3, bcb, store, tesouro

log = logging.getLogger("fin.market")

MAX_AGE = timedelta(hours=20)      # fonte ok mais nova que isso não é buscada de novo
RETRY_AFTER = timedelta(hours=1)   # fonte que falhou só é tentada de novo depois disso
SOURCES = ("sgs", "focus", "tesouro", "b3")


def httpx_get(url: str) -> bytes:
    resp = httpx.get(url, timeout=30, follow_redirects=True,
                     headers={"User-Agent": "assistente-financeiro"})
    resp.raise_for_status()
    return resp.content


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def due_sources(conn: sqlite3.Connection, now_utc: datetime, force: bool = False) -> list[str]:
    if force:
        return list(SOURCES)
    seen = store.attempts(conn)
    due = []
    for s in SOURCES:
        r = seen.get(s)
        if r is None:
            due.append(s)
            continue
        age = now_utc - datetime.fromisoformat(r["attempted_at"])
        if age >= (MAX_AGE if r["ok"] else RETRY_AFTER):
            due.append(s)
    return due


def refresh(conn: sqlite3.Connection, now_utc: datetime, today: date,
            http: Callable[[str], bytes] = httpx_get, force: bool = False) -> dict[str, str]:
    """Devolve fonte -> 'ok' | 'em dia' | 'falhou (Classe)'. Nunca levanta por falha de rede."""
    due = due_sources(conn, now_utc, force)
    report = {s: "em dia" for s in SOURCES if s not in due}
    fetched: dict[str, object] = {}
    for source in due:  # fase de rede: nada é gravado aqui
        try:
            if source == "sgs":
                fetched[source] = {name: bcb.fetch_sgs(http, name, today) for name in bcb.SGS_SERIES}
            elif source == "focus":
                fetched[source] = bcb.fetch_focus(http, today)
            elif source == "tesouro":
                fetched[source] = tesouro.fetch(http)
            else:
                fetched[source] = b3.fetch(http, today)
            if not fetched[source] or (source == "sgs" and not all(fetched[source].values())):
                raise ValueError("sem dados")
        except Exception as err:  # noqa: BLE001 - qualquer falha de fonte vira registro, não queda
            log.warning("mercado: %s falhou (%s)", source, type(err).__name__)
            report[source] = f"falhou ({type(err).__name__})"
            fetched.pop(source, None)
            store.record_attempt(conn, source, _iso(now_utc), False, type(err).__name__)
    stamp = _iso(now_utc)
    for source, data in fetched.items():
        if source == "sgs":
            for name, points in data.items():
                store.save_sgs(conn, name, points, stamp)
        elif source == "focus":
            store.save_focus(conn, data, stamp)
        elif source == "tesouro":
            store.save_tesouro(conn, data, stamp)
        else:
            store.save_quotes(conn, data, stamp)
        store.record_attempt(conn, source, stamp, True)
        report[source] = "ok"
    return report


def daily_job(conn: sqlite3.Connection, now_utc: datetime, today: date,
              http: Callable[[str], bytes] = httpx_get) -> None:
    """Gancho do laço do bot: só busca o que venceu; commit antes (sem escrita durante a rede)."""
    if not due_sources(conn, now_utc):
        return
    conn.commit()
    refresh(conn, now_utc, today, http)
    conn.commit()
