"""Cache local dos dados de mercado. Sem commit: quem chama commita."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date

from fin.market.b3 import Quote
from fin.market.bcb import FocusPoint, SgsPoint
from fin.market.tesouro import TesouroRow


@dataclass(frozen=True)
class Point:
    date: str
    value: float


@dataclass(frozen=True)
class Snapshot:
    """O que o Calculista sabe do mercado, cada número com a data da sua fonte."""
    today: date
    cdi_aa: Point | None                 # % a.a.
    selic: Point | None                  # meta, % a.a.
    tr_month: Point | None               # TR do mês, %
    ipca_last: Point | None              # IPCA do último mês publicado, %
    ipca_12m: float | None               # IPCA acumulado em 12 meses, % (a partir do SGS)
    ipca_ytd: float | None               # IPCA acumulado no ano corrente até o último mês publicado, %
    ipca_ytd_months: int                 # quantos meses do ano já foram publicados
    focus_selic: dict[int, tuple[float, float | None]]   # ano -> (mediana, desvio-padrão), % a.a.
    focus_ipca: dict[int, tuple[float, float | None]]
    focus_date: str | None
    tesouro: tuple[TesouroRow, ...]
    tesouro_date: str | None
    fetched: dict[str, str]              # fonte -> quando o código buscou (UTC)


def save_sgs(conn: sqlite3.Connection, series: str, points: list[SgsPoint], fetched_at: str) -> None:
    conn.executemany(
        "INSERT INTO market_series(series, date, value, end_date, fetched_at) VALUES (?,?,?,?,?)"
        " ON CONFLICT(series, date) DO UPDATE SET value=excluded.value, end_date=excluded.end_date,"
        " fetched_at=excluded.fetched_at",
        [(series, p.date, p.value, p.end_date, fetched_at) for p in points])


def save_focus(conn: sqlite3.Connection, points: list[FocusPoint], fetched_at: str) -> None:
    conn.executemany(
        "INSERT INTO market_focus(indicator, ref_year, data_date, median, stddev, fetched_at)"
        " VALUES (?,?,?,?,?,?) ON CONFLICT(indicator, ref_year) DO UPDATE SET"
        " data_date=excluded.data_date, median=excluded.median, stddev=excluded.stddev,"
        " fetched_at=excluded.fetched_at WHERE excluded.data_date >= market_focus.data_date",
        [(p.indicator, p.ref_year, p.data_date, p.median, p.stddev, fetched_at) for p in points])


def save_tesouro(conn: sqlite3.Connection, rows: list[TesouroRow], fetched_at: str) -> None:
    """Substitui tudo: só a data-base mais recente interessa (título vencido some)."""
    conn.execute("DELETE FROM market_tesouro")
    conn.executemany(
        "INSERT OR REPLACE INTO market_tesouro(kind, maturity, base_date, buy_rate, sell_rate,"
        " buy_pu, sell_pu, fetched_at) VALUES (?,?,?,?,?,?,?,?)",
        [(r.kind, r.maturity, r.base_date, r.buy_rate, r.sell_rate, r.buy_pu, r.sell_pu,
          fetched_at) for r in rows])


def save_quotes(conn: sqlite3.Connection, quotes: list[Quote], fetched_at: str) -> None:
    conn.executemany(
        "INSERT INTO market_quotes(ticker, date, close_cents, fetched_at) VALUES (?,?,?,?)"
        " ON CONFLICT(ticker) DO UPDATE SET date=excluded.date, close_cents=excluded.close_cents,"
        " fetched_at=excluded.fetched_at WHERE excluded.date >= market_quotes.date",
        [(q.ticker, q.date, q.close_cents, fetched_at) for q in quotes])


def quotes(conn: sqlite3.Connection) -> dict[str, Quote]:
    return {r["ticker"]: Quote(r["ticker"], r["date"], r["close_cents"])
            for r in conn.execute("SELECT * FROM market_quotes ORDER BY ticker")}


def record_attempt(conn: sqlite3.Connection, source: str, now_iso: str, ok: bool,
                   note: str | None = None) -> None:
    conn.execute(
        "INSERT INTO market_meta(source, attempted_at, ok, fetched_at, note) VALUES (?,?,?,?,?)"
        " ON CONFLICT(source) DO UPDATE SET attempted_at=excluded.attempted_at, ok=excluded.ok,"
        " fetched_at=CASE WHEN excluded.ok = 1 THEN excluded.attempted_at"
        " ELSE market_meta.fetched_at END, note=excluded.note",
        (source, now_iso, int(ok), now_iso if ok else None, note))


def attempts(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {r["source"]: r for r in conn.execute("SELECT * FROM market_meta")}


def latest(conn: sqlite3.Connection, series: str, on: date) -> Point | None:
    r = conn.execute("SELECT date, value FROM market_series WHERE series = ? AND date <= ?"
                     " ORDER BY date DESC LIMIT 1", (series, on.isoformat())).fetchone()
    return Point(r["date"], r["value"]) if r else None


def history(conn: sqlite3.Connection, series: str, since: date, until: date) -> list[Point]:
    return [Point(r["date"], r["value"]) for r in conn.execute(
        "SELECT date, value FROM market_series WHERE series = ? AND date >= ? AND date <= ?"
        " ORDER BY date", (series, since.isoformat(), until.isoformat()))]


def _ipca_12m(conn: sqlite3.Connection, on: date) -> float | None:
    rows = [r[0] for r in conn.execute(
        "SELECT value FROM market_series WHERE series = 'ipca_mensal' AND date <= ?"
        " ORDER BY date DESC LIMIT 12", (on.isoformat(),))]
    if len(rows) < 12:
        return None
    acc = 1.0
    for v in rows:
        acc *= 1 + v / 100
    return (acc - 1) * 100


def _ipca_ytd(conn: sqlite3.Connection, on: date) -> tuple[float | None, int]:
    rows = [r[0] for r in conn.execute(
        "SELECT value FROM market_series WHERE series = 'ipca_mensal' AND date >= ? AND date <= ?"
        " ORDER BY date", (f"{on.year}-01-01", on.isoformat()))]
    if not rows:
        return None, 0
    acc = 1.0
    for v in rows:
        acc *= 1 + v / 100
    return (acc - 1) * 100, len(rows)


def _focus(conn: sqlite3.Connection, indicator: str):
    rows = conn.execute("SELECT ref_year, median, stddev, data_date FROM market_focus"
                        " WHERE indicator = ? ORDER BY ref_year", (indicator,)).fetchall()
    return ({r["ref_year"]: (r["median"], r["stddev"]) for r in rows},
            max((r["data_date"] for r in rows), default=None))


def tesouro_rows(conn: sqlite3.Connection) -> list[TesouroRow]:
    return [TesouroRow(r["kind"], r["maturity"], r["base_date"], r["buy_rate"], r["sell_rate"],
                       r["buy_pu"], r["sell_pu"])
            for r in conn.execute("SELECT * FROM market_tesouro ORDER BY kind, maturity")]


def load_snapshot(conn: sqlite3.Connection, today: date) -> Snapshot:
    selic_year, focus_date = _focus(conn, "Selic")
    ipca_year, focus_date_ipca = _focus(conn, "IPCA")
    tesouro = tesouro_rows(conn)
    ytd, ytd_n = _ipca_ytd(conn, today)
    ipca_dates = [d for d in (focus_date, focus_date_ipca) if d]
    return Snapshot(
        today=today, cdi_aa=latest(conn, "cdi_aa", today), selic=latest(conn, "selic_meta", today),
        tr_month=latest(conn, "tr", today), ipca_last=latest(conn, "ipca_mensal", today),
        ipca_12m=_ipca_12m(conn, today), ipca_ytd=ytd, ipca_ytd_months=ytd_n, focus_selic=selic_year, focus_ipca=ipca_year,
        focus_date=max(ipca_dates) if ipca_dates else None, tesouro=tuple(tesouro),
        tesouro_date=tesouro[0].base_date if tesouro else None,
        fetched={s: r["fetched_at"] for s, r in attempts(conn).items() if r["fetched_at"]})
