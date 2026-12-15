"""Alpha Vantage: cotação e desempenho de ações, ETFs e FIIs (B3 e EUA) sob demanda.

Mesma fonte do MCP `alphavantage` instalado no OpenBot, mas chamada pelo CÓDIGO: a IA do bot
continua sem ferramentas; ela pede `calc` {kind:'ativo', tickers}, o código busca, calcula e
entrega os números prontos com fonte e data (regra do projeto: número de mercado só vem do código).

Chave gratuita (25 chamadas/dia, 1 por segundo): ALPHAVANTAGE_API_KEY no ambiente, ou
ALPHAVANTAGE_API_KEY_FILE com o caminho de um arquivo que contém só a chave. A chave nunca vai
para log, mensagem de erro nem para o subprocesso do claude (ver claude_cli._SECRET_PREFIXES).

Por ativo são 2 chamadas: TIME_SERIES_DAILY compact (últimos 100 pregões; o `full` é pago) e
TIME_SERIES_WEEKLY (histórico longo, grátis). Resultado fica em cache na memória por algumas horas.
Preços SEM ajuste de proventos: o retorno é só de preço (sem dividendos/JCP).
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

URL = "https://www.alphavantage.co/query"
DAILY_LIMIT = 22          # a chave grátis dá 25/dia; sobra margem para testes manuais
MIN_INTERVAL = 1.5        # segundos entre chamadas (limite de 1/s da chave grátis)
BURST_WAIT = 2.5          # espera antes de repetir quando a API reclama de rajada
CACHE_TTL = timedelta(hours=6)
MAX_TICKERS = 3
_B3 = re.compile(r"^[A-Z]{4}\d{1,2}[A-Z]?$")          # PETR4, BOVA11, TAEE11, KNRI11, SANB3F
_ANY = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")    # AAPL, BRK-B, IVV, PETR4.SAO

Http = Callable[[Mapping[str, str]], bytes]


class MarketDataError(Exception):
    """Mensagem curta e segura para o usuário (nunca contém a chave nem a URL)."""


class NoKey(MarketDataError):
    pass


class LimitReached(MarketDataError):
    pass


class Burst(MarketDataError):
    """Mais de 1 chamada por segundo: vale esperar e repetir uma vez."""


@dataclass(frozen=True)
class Bar:
    date: str   # AAAA-MM-DD
    close: float


@dataclass(frozen=True)
class AssetStats:
    ticker: str          # como o usuário escreveu (PETR4)
    symbol: str          # como a Alpha Vantage chama (PETR4.SAO)
    currency: str        # BRL ou USD
    last_date: str
    last_close: float
    change_1d: float | None      # % sobre o pregão anterior
    returns: dict[str, float]    # "1 mês" -> %, só períodos cobertos pelos dados
    vol_1y: float | None         # volatilidade anualizada (% a.a.), semanal, 52 semanas
    max_drawdown_1y: float | None  # maior queda do topo ao fundo em 52 semanas, %
    high_52w: float | None
    low_52w: float | None
    sma_50: float | None
    weeks: int                   # semanas de histórico usadas


def normalize_ticker(raw: object) -> tuple[str, str] | None:
    """('PETR4', 'PETR4.SAO') | ('AAPL', 'AAPL') | None se não parece um ticker."""
    if not isinstance(raw, str):
        return None
    t = raw.strip().upper().removesuffix(".SA")
    if t.endswith(".SAO"):
        base = t[:-4]
        return (base, t) if _B3.match(base) else None
    if _B3.match(t):
        return t, f"{t}.SAO"
    return (t, t) if _ANY.match(t) else None


def load_key(env: Mapping[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    key = (env.get("ALPHAVANTAGE_API_KEY") or "").strip()
    if key:
        return key
    path = (env.get("ALPHAVANTAGE_API_KEY_FILE") or "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip() or None
        except OSError:
            return None
    return None


def httpx_get(params: Mapping[str, str]) -> bytes:
    import httpx
    try:
        resp = httpx.get(URL, params=dict(params), timeout=30,
                         headers={"User-Agent": "assistente-financeiro"})
        resp.raise_for_status()
    except httpx.HTTPError:
        # a exceção do httpx traz a URL, e a URL traz a chave: nunca repassar
        raise MarketDataError("a Alpha Vantage não respondeu") from None
    return resp.content


def _series(payload: dict, key: str) -> list[Bar]:
    raw = payload.get(key)
    if not isinstance(raw, dict):
        return []
    out = []
    for d, row in raw.items():
        try:
            close = float(row["4. close"])
            datetime.strptime(d, "%Y-%m-%d")
        except (KeyError, TypeError, ValueError):
            continue
        if close > 0:
            out.append(Bar(d, close))
    out.sort(key=lambda b: b.date)
    return out


def parse(raw: bytes, key: str) -> list[Bar]:
    """Série ordenada (antiga -> nova). LimitReached/MarketDataError nas respostas de erro."""
    try:
        payload = json.loads(raw)
    except ValueError:
        raise MarketDataError("resposta da Alpha Vantage ilegível") from None
    if not isinstance(payload, dict):
        raise MarketDataError("resposta da Alpha Vantage ilegível")
    if "Error Message" in payload:
        raise MarketDataError("ticker não encontrado na Alpha Vantage")
    bars = _series(payload, key)
    if not bars and ("Note" in payload or "Information" in payload):
        note = str(payload.get("Note") or payload.get("Information")).lower()
        if "per second" in note or "burst" in note:
            raise Burst("muitas consultas seguidas na Alpha Vantage")
        raise LimitReached("limite diário da Alpha Vantage atingido (25 consultas/dia na chave grátis)")
    if not bars:
        raise MarketDataError("a Alpha Vantage não devolveu preços para esse ticker")
    return bars


def _pct(a: float, b: float) -> float:
    return (b / a - 1) * 100


def _close_on_or_before(bars: list[Bar], day: str) -> Bar | None:
    found = None
    for b in bars:
        if b.date <= day:
            found = b
        else:
            break
    return found


def compute(ticker: str, symbol: str, daily: list[Bar], weekly: list[Bar]) -> AssetStats:
    last = daily[-1] if daily else weekly[-1]
    if weekly and weekly[-1].date > last.date:
        last = weekly[-1]
    end = date.fromisoformat(last.date)
    change_1d = _pct(daily[-2].close, daily[-1].close) if len(daily) >= 2 else None

    returns: dict[str, float] = {}
    periods = (("1 mês", 30, daily), ("3 meses", 91, daily), ("12 meses", 365, weekly),
               ("3 anos", 3 * 365, weekly), ("5 anos", 5 * 365, weekly))
    for label, days, bars in periods:
        if not bars or bars[0].date > (end - timedelta(days=days)).isoformat():
            continue  # a série não cobre o período inteiro: não inventa
        base = _close_on_or_before(bars, (end - timedelta(days=days)).isoformat())
        if base is not None:
            returns[label] = _pct(base.close, last.close)

    year = [b for b in weekly if b.date > (end - timedelta(days=365)).isoformat()]
    vol = mdd = hi = lo = None
    if len(year) >= 26:
        rets = [math.log(year[i].close / year[i - 1].close) for i in range(1, len(year))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        vol = math.sqrt(var) * math.sqrt(52) * 100
        peak, worst = year[0].close, 0.0
        for b in year:
            peak = max(peak, b.close)
            worst = min(worst, _pct(peak, b.close))
        mdd = worst
        hi, lo = max(b.close for b in year), min(b.close for b in year)
    sma = sum(b.close for b in daily[-50:]) / 50 if len(daily) >= 50 else None
    return AssetStats(ticker, symbol, "BRL" if symbol.endswith(".SAO") else "USD", last.date,
                      last.close, change_1d, returns, vol, mdd, hi, lo, sma, len(weekly))


class Client:
    """Busca com cache, intervalo mínimo e teto diário. Seguro para várias threads."""

    def __init__(self, key: str | None, http: Http = httpx_get,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], datetime] = datetime.now,
                 daily_limit: int = DAILY_LIMIT):
        self._key, self._http, self._clock, self._sleep, self._now = key, http, clock, sleep, now
        self._limit = daily_limit
        self._cache: dict[str, tuple[datetime, AssetStats]] = {}
        self._calls: dict[str, int] = {}
        self._last = -math.inf
        self._lock = threading.Lock()

    def _get(self, function: str, symbol: str, extra: Mapping[str, str] = {}) -> bytes:
        today = self._now().date().isoformat()
        if self._calls.get(today, 0) >= self._limit:
            raise LimitReached("cheguei ao limite de consultas de bolsa de hoje; tente amanhã")
        wait = MIN_INTERVAL - (self._clock() - self._last)
        if wait > 0:
            self._sleep(wait)
        self._calls = {today: self._calls.get(today, 0) + 1}
        self._last = self._clock()
        return self._http({"function": function, "symbol": symbol, **extra, "apikey": self._key})

    def _fetch(self, function: str, symbol: str, key: str,
               extra: Mapping[str, str] = {}) -> list[Bar]:
        try:
            return parse(self._get(function, symbol, extra), key)
        except Burst:
            self._sleep(BURST_WAIT)
            try:
                return parse(self._get(function, symbol, extra), key)
            except Burst:
                raise MarketDataError("a Alpha Vantage pediu para esperar; tente em 1 minuto") from None

    def stats(self, ticker: str, symbol: str) -> AssetStats:
        if not self._key:
            raise NoKey("a chave da Alpha Vantage não está configurada no bot")
        with self._lock:
            hit = self._cache.get(symbol)
            if hit and self._now() - hit[0] < CACHE_TTL:
                return hit[1]
            daily = self._fetch("TIME_SERIES_DAILY", symbol, "Time Series (Daily)",
                                {"outputsize": "compact"})
            weekly = self._fetch("TIME_SERIES_WEEKLY", symbol, "Weekly Time Series")
            result = compute(ticker, symbol, daily, weekly)
            self._cache[symbol] = (self._now(), result)
            return result


_default: Client | None = None


def default_client() -> Client:
    global _default
    if _default is None:
        _default = Client(load_key())
    return _default


def _num(v: float, currency: str) -> str:
    sym = "R$" if currency == "BRL" else "US$"
    return f"{sym} {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _p(v: float) -> str:
    return f"{v:+.1f}%".replace(".", ",")


def render(stats: list[AssetStats], errors: list[str]) -> tuple[str, str]:
    """(corpo para a IA, premissas que o código anexa à resposta)."""
    lines = []
    for s in stats:
        lines.append(f"{s.ticker} ({s.currency}): fechamento {_num(s.last_close, s.currency)} em "
                     f"{s.last_date}" + (f", {_p(s.change_1d)} no dia" if s.change_1d is not None else ""))
        if s.returns:
            lines.append("  Variação de preço: " + "; ".join(f"{k} {_p(v)}" for k, v in s.returns.items()))
        if s.high_52w is not None and s.vol_1y is not None and s.max_drawdown_1y is not None:
            vol = f"{s.vol_1y:.1f}".replace(".", ",")
            lines.append(f"  52 semanas: máxima {_num(s.high_52w, s.currency)}, mínima "
                         f"{_num(s.low_52w, s.currency)}, maior queda topo-fundo "
                         f"{_p(s.max_drawdown_1y)}, volatilidade {vol}% a.a.")
        if s.sma_50 is not None:
            pos = "acima" if s.last_close >= s.sma_50 else "abaixo"
            lines.append(f"  Média dos últimos 50 pregões: {_num(s.sma_50, s.currency)} "
                         f"(preço {pos} da média, {_p(_pct(s.sma_50, s.last_close))})")
        if s.weeks < 52:
            lines.append(f"  Histórico curto: só {s.weeks} semanas disponíveis.")
    lines += [f"{e}" for e in errors]
    body = "ATIVOS (Alpha Vantage, calculado pelo código):\n" + "\n".join(x for x in lines if x)
    if not stats:
        return body, ""
    dates = sorted({s.last_date for s in stats})
    premises = ("Premissas: fonte Alpha Vantage, fechamento de " + ", ".join(dates) + " (atraso de "
                "pelo menos 1 pregão). Variação só de preço, sem dividendos/JCP e sem ajuste de "
                "desdobramento. Desempenho passado não garante resultado futuro; isto é informação, "
                "não recomendação de compra ou venda.")
    return body, premises


def collect(tickers: list[str], client: Client | None = None) -> tuple[list[AssetStats], list[str]]:
    """Busca cada ticker: (estatísticas, mensagens de erro já em português)."""
    client = client or default_client()
    stats: list[AssetStats] = []
    errors: list[str] = []
    for raw in tickers:
        norm = normalize_ticker(raw)
        if norm is None:
            errors.append(f"{raw}: não parece um ticker válido.")
            continue
        try:
            stats.append(client.stats(*norm))
        except (NoKey, LimitReached) as err:
            errors.append(f"Não consegui consultar a bolsa: {err}.")
            break
        except MarketDataError as err:
            errors.append(f"{norm[0]}: {err}.")
    return stats, errors


def analyze(tickers: list[str], client: Client | None = None) -> tuple[str, str]:
    return render(*collect(tickers, client))
