"""Cota diária e intervalo entre chamadas da Alpha Vantage, guardados no banco (spec E9 §2.1 d).

Bot, `fin ativo` e (na E9.1) os agentes dividem a mesma cota pelo banco: a reserva é atômica
(`BEGIN IMMEDIATE`) e commitada ANTES da rede, então reiniciar o processo não zera nada e dois
processos juntos não passam do teto. Nenhuma transação fica aberta durante o HTTP ou a espera:
quem precisa esperar o intervalo recebe quanto falta e espera fora do banco.

Tetos por dia (data local de São Paulo): 22 no total (a chave grátis dá 25; folga de 3), com o
bucket `agents` limitado a 8. O `user` (chat, `/investir`, `fin ativo`) usa o resto, então tem
pelo menos 14. O fuso em que a Alpha Vantage zera a cota não está documentado; a folga cobre.

Resposta `Note`/`Information` da fonte marca o dia como esgotado (`app_state.av_exhausted:DIA`):
nenhum bucket chama de novo até o dia seguinte.

Prazo (as tabelas são da E9): linhas de `api_quota` e chaves `av_exhausted:*` com mais de 30 dias
são apagadas a cada reserva.
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from fin.normalize import LOCAL_TZ

log = logging.getLogger(__name__)

PROVIDER = "alphavantage"
TOTAL_LIMIT = 22
BUCKET_LIMITS = {"agents": 8, "user": TOTAL_LIMIT}
_LIMITS = {PROVIDER: (TOTAL_LIMIT, BUCKET_LIMITS)}
# A chave grátis aceita 1 chamada por segundo; sobra meio segundo. Custo: consultas seguidas
# esperam 1,5 s entre si (3 ativos sem cache = 6 chamadas = ~7,5 s). O Client desiste depois de
# 10 s de espera somada (alphavantage.MAX_WAIT_S).
MIN_INTERVAL_S = 1.5
LAST_CALL_KEY = "av_last_call_at"
EXHAUSTED_PREFIX = "av_exhausted:"
KEEP_DAYS = 30


@dataclass(frozen=True)
class Slot:
    granted: bool
    wait_s: float = 0.0
    reason: str = ""   # "" quando concedido | "intervalo" | "cota" | "esgotado"


def local_day(now: datetime) -> str:
    """Data local (America/Sao_Paulo) de um instante. Sem fuso, o instante é tratado como UTC."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(LOCAL_TZ).date().isoformat()


def _limits(provider: str, bucket: str) -> tuple[int, int]:
    if provider not in _LIMITS:
        raise ValueError(f"provedor sem cota definida: {provider}")
    total, buckets = _LIMITS[provider]
    if bucket not in buckets:
        raise ValueError(f"bucket de cota inválido: {bucket}")
    return total, buckets[bucket]


def _exhausted_key(day: str) -> str:
    return f"{EXHAUSTED_PREFIX}{day}"


def _begin(conn: sqlite3.Connection) -> None:
    """Abre uma transação de escrita curta. Escrita pendente do chamador (ex.: o registro de uso
    da IA no chat) é commitada antes: nada fica preso no banco enquanto a rede responde."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")


def _is_exhausted(conn: sqlite3.Connection, day: str) -> bool:
    return conn.execute("SELECT 1 FROM app_state WHERE key = ?",
                        (_exhausted_key(day),)).fetchone() is not None


def _take(conn: sqlite3.Connection, provider: str, bucket: str, day: str) -> int | None:
    """Dentro de uma transação aberta: +1 no bucket se cabe nos dois tetos. None = sem cota."""
    total, cap = _limits(provider, bucket)
    if _is_exhausted(conn, day):
        return None
    conn.execute("INSERT INTO api_quota(provider, day, bucket, calls) VALUES (?, ?, ?, 0)"
                 " ON CONFLICT DO NOTHING", (provider, day, bucket))
    rows = conn.execute(
        "UPDATE api_quota SET calls = calls + 1"
        " WHERE provider = ? AND day = ? AND bucket = ? AND calls < ?"
        "   AND (SELECT COALESCE(SUM(calls), 0) FROM api_quota"
        "         WHERE provider = ? AND day = ?) < ?"
        " RETURNING calls",
        (provider, day, bucket, cap, provider, day, total)).fetchall()
    return rows[0][0] if rows else None


def _purge(conn: sqlite3.Connection, provider: str, day: str) -> None:
    cutoff = (date.fromisoformat(day) - timedelta(days=KEEP_DAYS)).isoformat()
    conn.execute("DELETE FROM api_quota WHERE provider = ? AND day < ?", (provider, cutoff))
    conn.execute("DELETE FROM app_state WHERE key LIKE 'av\\_exhausted:%' ESCAPE '\\' AND key < ?",
                 (_exhausted_key(cutoff),))


def _run(conn: sqlite3.Connection, fn):
    _begin(conn)
    try:
        out = fn()
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return out


def reserve(conn: sqlite3.Connection, provider: str, bucket: str, day: str) -> bool:
    """Reserva 1 chamada (contrato da spec §8). False = sem cota hoje; não chame a fonte."""
    def go() -> bool:
        ok = _take(conn, provider, bucket, day) is not None
        _purge(conn, provider, day)
        return ok
    return _run(conn, go)


def used(conn: sqlite3.Connection, provider: str, day: str) -> int:
    row = conn.execute("SELECT COALESCE(SUM(calls), 0) FROM api_quota WHERE provider = ? AND day = ?",
                       (provider, day)).fetchone()
    return int(row[0])


def is_exhausted(conn: sqlite3.Connection, day: str) -> bool:
    return _is_exhausted(conn, day)


def mark_exhausted(conn: sqlite3.Connection, day: str, now: datetime) -> None:
    """A fonte devolveu `Note`/`Information`: ninguém chama de novo até o dia seguinte."""
    _run(conn, lambda: conn.execute(
        "INSERT INTO app_state(key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (_exhausted_key(day), _iso(now))))


def _iso(now: datetime) -> str:
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(UTC).isoformat(timespec="milliseconds")


def _last_call_ts(conn: sqlite3.Connection) -> float | None:
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (LAST_CALL_KEY,)).fetchone()
    if row is None:
        return None
    try:
        return datetime.fromisoformat(row[0]).timestamp()
    except (TypeError, ValueError):
        return None   # valor estranho: trata como sem chamada anterior (a cota continua valendo)


def acquire(conn: sqlite3.Connection, bucket: str, now: datetime, *, provider: str = PROVIDER,
            min_interval: float | None = None) -> Slot:
    """Numa transação curta: confere o dia esgotado, o intervalo desde a última chamada de QUALQUER
    processo (`av_last_call_at`), reserva a cota e carimba a chamada. Commita antes de devolver.
    Se falta intervalo, devolve quanto esperar sem reservar nada (a espera é do chamador, fora do
    banco)."""
    min_interval = MIN_INTERVAL_S if min_interval is None else min_interval
    day = local_day(now)
    ts = (now if now.tzinfo else now.replace(tzinfo=UTC)).timestamp()
    _limits(provider, bucket)   # bucket inválido falha antes de abrir transação

    def go() -> Slot:
        if _is_exhausted(conn, day):
            return Slot(False, reason="esgotado")
        last = _last_call_ts(conn)
        gap = None if last is None else ts - last
        # gap < -intervalo: o relógio do PC voltou (ajuste de hora); esperar o carimbo antigo
        # travaria a fonte por horas, então segue e o carimbo é sobrescrito
        if gap is not None and -min_interval <= gap < min_interval:
            return Slot(False, wait_s=min(min_interval, min_interval - gap), reason="intervalo")
        if _take(conn, provider, bucket, day) is None:
            return Slot(False, reason="cota")
        conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?)"
                     " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (LAST_CALL_KEY, _iso(now)))
        _purge(conn, provider, day)
        return Slot(True)
    return _run(conn, go)
