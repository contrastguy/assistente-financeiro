"""Alpha Vantage: cotação e desempenho de ações, ETFs e FIIs (B3 e EUA) sob demanda.

Mesma fonte do MCP `alphavantage` instalado no OpenBot, mas chamada pelo CÓDIGO: a IA do bot
continua sem ferramentas; ela pede `calc` {kind:'ativo', tickers}, o código busca, calcula e
entrega os números prontos com fonte e data (regra do projeto: número de mercado só vem do código).

Chave gratuita (25 chamadas/dia, 1 por segundo): ALPHAVANTAGE_API_KEY no ambiente, ou
ALPHAVANTAGE_API_KEY_FILE com o caminho de um arquivo que contém só a chave. A chave nunca vai
para log, mensagem de erro nem para o subprocesso do claude (ver claude_cli._SECRET_PREFIXES).

Por ativo são 2 chamadas: TIME_SERIES_DAILY compact (últimos 100 pregões; o `full` é pago) e
TIME_SERIES_WEEKLY (histórico longo, grátis). Cota, intervalo entre chamadas e cache ficam no BANCO
(`market/quota.py`, tabelas `api_quota` e `api_cache`): bot e `fin ativo` dividem tudo, e reiniciar
não zera a cota. Nenhuma trava ou transação fica presa durante o HTTP ou a espera.
Preços SEM ajuste de proventos: o retorno é só de preço (sem dividendos/JCP).
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from fin.market import quota

log = logging.getLogger(__name__)

URL = "https://www.alphavantage.co/query"
DAILY_TTL = timedelta(hours=6)       # série diária (cotação do dia)
WEEKLY_TTL_US = timedelta(days=7)    # série semanal de ativo dos EUA (CFO); B3 fica em 6 h
CACHE_KEEP = timedelta(days=30)      # linha de cache mais velha que isso é apagada
MAX_WAIT_S = 10.0                    # espera total pelo intervalo antes de desistir
MAX_TICKERS = 3
LIMIT_TEXT = "limite diário da fonte atingido, volto amanhã"
BUSY_TEXT = "muitas consultas seguidas, tente de novo em instantes"
PREMIUM_TEXT = "essa consulta não está disponível na chave grátis"
NOTICE_LOG_CHARS = 80
# Avisos `Note`/`Information` da fonte, testados nesta ordem (vence o primeiro que casar):
#  1) rajada forte: "per second"/"per-second", "spreading out", "burst". O aviso real de rajada
#     também cita "(25 requests per day)" ao oferecer o plano pago, então precisa vir antes do diário;
#  2) diário: "per day" ou "daily" como palavra solta ("TIME_SERIES_DAILY" num aviso premium não conta);
#  3) rajada fraca: "per minute", "higher api call frequency" (o misto "por minuto + por dia" é diário);
#  4) premium (os avisos de diário e de rajada também citam os planos premium, por isso por último);
#  5) desconhecido: esgota o dia, como medida conservadora.
_NOTICE_BURST = re.compile(r"per[- ]second|spreading out|burst")
_NOTICE_DAILY = re.compile(r"per day|(?<![a-z_])daily\b")
_NOTICE_BUSY = re.compile(r"per minute|higher api call frequency")
_NOTICE_PREMIUM = re.compile(r"premium")
_URL = re.compile(r"https?://\S+")
# "api key as X", "API key is: X", "api_key=X", "apikey: X", '"apikey": "X"' e "key as/is/=/: X".
# Exige o separador (as/is/=/:), para não apagar a palavra seguinte em "API key and try again".
_KEY_HINT = re.compile(
    r"(?<![a-z0-9])(api[ _-]?key|key)\"?(?:\s+(?:as|is)\b\s*[=:]?|\s*[=:])\s*\"?[^\s\",}]+",
    re.IGNORECASE)
_B3 = re.compile(r"^[A-Z]{4}\d{1,2}[A-Z]?$")          # PETR4, BOVA11, TAEE11, KNRI11, SANB3F
_ANY = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")    # AAPL, BRK-B, IVV, PETR4.SAO

Http = Callable[[Mapping[str, str]], bytes]


class MarketDataError(Exception):
    """Mensagem curta e segura para o usuário (nunca contém a chave nem a URL)."""


class NoKey(MarketDataError):
    pass


class LimitReached(MarketDataError):
    """Sem cota hoje. `category`: "cota" (teto do banco), "diario" ou "desconhecido" (aviso da
    fonte que esgota o dia)."""

    def __init__(self, message: str = LIMIT_TEXT, category: str = "cota"):
        super().__init__(message)
        self.category = category


class Busy(MarketDataError):
    """Aviso de rajada (por segundo/minuto): passageiro, não esgota o dia."""


class PremiumOnly(MarketDataError):
    """Consulta que a chave grátis não cobre: vale só para esse ticker/função."""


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


def _redact(text: str, secret: str | None) -> str:
    """Trecho de aviso que pode ir para o log: sem a chave, sem URL e cortado."""
    if secret:
        text = text.replace(secret, "<chave>")
    text = _KEY_HINT.sub(r"\1 <chave>", _URL.sub("<url>", text))
    return " ".join(text.split())[:NOTICE_LOG_CHARS]


def classify_notice(text: str) -> str:
    """"diario" | "rajada" | "premium" | "desconhecido" (sem diferenciar maiúsculas)."""
    low = text.lower()
    if _NOTICE_BURST.search(low):
        return "rajada"
    if _NOTICE_DAILY.search(low):
        return "diario"
    if _NOTICE_BUSY.search(low):
        return "rajada"
    if _NOTICE_PREMIUM.search(low):
        return "premium"
    return "desconhecido"


def _notice_error(payload: dict, secret: str | None) -> MarketDataError:
    text = " ".join(str(payload[k]) for k in ("Note", "Information") if k in payload)
    category = classify_notice(text)
    if category == "rajada":
        return Busy(BUSY_TEXT)
    if category == "premium":
        return PremiumOnly(PREMIUM_TEXT)
    if category == "desconhecido":   # conservador: esgota o dia, mas deixa rastro para ajustar
        log.warning("Alpha Vantage: aviso desconhecido tratado como limite diário: %s",
                    _redact(text, secret))
    return LimitReached(LIMIT_TEXT, category)


def parse(raw: bytes, key: str, secret: str | None = None) -> list[Bar]:
    """Série ordenada (antiga -> nova). LimitReached/MarketDataError nas respostas de erro.

    `Note`/`Information` nunca vira dado (nem com preços junto, nem no cache). Pelo texto:
    limite diário ou texto desconhecido -> LimitReached (esgota o dia); rajada -> Busy;
    consulta premium -> PremiumOnly. `secret` (a chave) só serve para tirá-la do log."""
    try:
        payload = json.loads(raw)
    except ValueError:
        raise MarketDataError("resposta da Alpha Vantage ilegível") from None
    if not isinstance(payload, dict):
        raise MarketDataError("resposta da Alpha Vantage ilegível")
    if "Error Message" in payload:
        raise MarketDataError("ticker não encontrado na Alpha Vantage")
    if "Note" in payload or "Information" in payload:
        raise _notice_error(payload, secret)
    bars = _series(payload, key)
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


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Client:
    """Busca com cache, intervalo e cota no banco (`market/quota.py`). Sem contador em memória:
    dois `Client` no mesmo banco dividem cota, intervalo e cache, e um `Client` novo (reinício)
    não zera nada. Não segura trava nem transação durante o HTTP ou a espera do intervalo.
    Um `Client` por conexão; a conexão é do chamador (bot, `fin ativo`)."""

    def __init__(self, key: str | None, http: Http, conn: sqlite3.Connection, bucket: str, *,
                 now: Callable[[], datetime] = _utcnow,
                 sleep: Callable[[float], None] = time.sleep):
        if bucket not in quota.BUCKET_LIMITS:
            raise ValueError(f"bucket de cota inválido: {bucket}")
        self._key, self._http, self._conn, self._bucket = key, http, conn, bucket
        self._now, self._sleep = now, sleep

    def _utc(self) -> datetime:
        now = self._now()
        return now if now.tzinfo else now.replace(tzinfo=UTC)   # sem fuso = UTC

    def _log(self, function: str, symbol: str, status: str) -> None:
        # nunca a chave nem a URL: só função, ticker, bucket e status
        log.info("alphavantage %s %s bucket=%s status=%s", function, symbol, self._bucket, status)

    @staticmethod
    def _cache_key(function: str, symbol: str) -> str:
        return f"{function}:{symbol}"

    @staticmethod
    def _ttl(function: str, symbol: str) -> timedelta:
        if function == "TIME_SERIES_WEEKLY" and not symbol.endswith(".SAO"):
            return WEEKLY_TTL_US
        return DAILY_TTL

    def _cached(self, function: str, symbol: str) -> list[Bar] | None:
        try:
            row = self._conn.execute(
                "SELECT fetched_at, body_json FROM api_cache WHERE provider = ? AND cache_key = ?",
                (quota.PROVIDER, self._cache_key(function, symbol))).fetchone()
        except sqlite3.Error as err:
            log.warning("cache da Alpha Vantage ilegível (%s)", type(err).__name__)
            return None
        if row is None:
            return None
        try:
            age = self._utc() - datetime.fromisoformat(row[0])
            # idade negativa = fetched_at no futuro (o relógio do PC voltou): descarta e busca de
            # novo, como o carimbo do intervalo em quota.acquire; a nova linha sobrescreve esta
            if not timedelta(0) <= age < self._ttl(function, symbol):
                return None
            bars = [Bar(str(d), float(c)) for d, c in json.loads(row[1])["bars"]]
        except (TypeError, ValueError, KeyError):
            return None   # linha estranha: busca de novo (e sobrescreve)
        return bars or None

    def _store(self, function: str, symbol: str, bars: list[Bar]) -> None:
        """Só a série já validada (data, fechamento): nunca a resposta crua, a URL nem a chave."""
        now = self._utc()
        body = json.dumps({"bars": [[b.date, b.close] for b in bars]}, separators=(",", ":"))
        try:
            quota._begin(self._conn)
            self._conn.execute(
                "INSERT INTO api_cache(provider, cache_key, fetched_at, body_json) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(provider, cache_key) DO UPDATE SET fetched_at = excluded.fetched_at,"
                " body_json = excluded.body_json",
                (quota.PROVIDER, self._cache_key(function, symbol), quota._iso(now), body))
            self._conn.execute("DELETE FROM api_cache WHERE provider = ? AND fetched_at < ?",
                               (quota.PROVIDER, quota._iso(now - CACHE_KEEP)))
            self._conn.commit()
        except sqlite3.Error as err:   # cache é melhor esforço: o dado já está em mãos
            self._conn.rollback()
            log.warning("não gravei o cache da Alpha Vantage (%s)", type(err).__name__)

    def _slot(self, function: str, symbol: str) -> None:
        """Espera o intervalo (fora do banco, sem trava) e reserva a cota. Levanta se não há cota.

        Custo: chamadas seguidas esperam `quota.MIN_INTERVAL_S` (1,5 s) entre si, de qualquer
        processo; 3 ativos sem cache = 6 chamadas = ~7,5 s. Se a espera somar `MAX_WAIT_S` (10 s)
        sem liberar (outro processo chamando sem parar), desiste com "muitas consultas seguidas"."""
        waited = 0.0
        while True:
            try:
                slot = quota.acquire(self._conn, self._bucket, self._utc())
            except sqlite3.Error as err:
                self._log(function, symbol, "banco")
                log.warning("reserva de cota falhou (%s)", type(err).__name__)
                raise MarketDataError("o banco do bot estava ocupado; tente de novo em instantes") from None
            if slot.granted:
                return
            if slot.reason == "intervalo" and waited < MAX_WAIT_S:
                self._sleep(slot.wait_s)
                waited += slot.wait_s
                continue
            self._log(function, symbol, slot.reason)
            if slot.reason in ("cota", "esgotado"):
                raise LimitReached(LIMIT_TEXT)
            # Busy (não MarketDataError comum): o lote para aqui e os tickers seguintes saem só do
            # cache, em vez de cada um esperar mais MAX_WAIT_S
            raise Busy("muitas consultas seguidas na Alpha Vantage; tente em 1 minuto")

    def _exhaust(self) -> None:
        now = self._utc()
        try:
            quota.mark_exhausted(self._conn, quota.local_day(now), now)
        except sqlite3.Error as err:
            log.warning("não gravei o dia esgotado da Alpha Vantage (%s)", type(err).__name__)

    def _fetch(self, function: str, symbol: str, series_key: str,
               extra: Mapping[str, str] = {}) -> list[Bar]:
        hit = self._cached(function, symbol)
        if hit is not None:
            self._log(function, symbol, "cache")
            return hit
        self._slot(function, symbol)
        params = {"function": function, "symbol": symbol, **extra, "apikey": self._key}
        # o try envolve SÓ o HTTP: qualquer exceção dele pode trazer a URL, e a URL traz a chave.
        # Erro no parse/cálculo (bug) não passa por aqui e sobe como é.
        try:
            raw = self._http(params)
        except MarketDataError:
            self._log(function, symbol, "falhou")
            raise
        except Exception as err:
            self._log(function, symbol, "falhou")
            log.warning("Alpha Vantage: erro %s no HTTP", type(err).__name__)
            raise MarketDataError("a Alpha Vantage não respondeu") from None
        try:
            bars = parse(raw, series_key, self._key)
        except LimitReached as err:   # a chamada reservada já contou
            self._exhaust()
            self._log(function, symbol, f"esgotado-{err.category}")
            raise
        except Busy:
            self._log(function, symbol, "rajada")
            raise
        except PremiumOnly:
            self._log(function, symbol, "premium")
            raise
        except MarketDataError:
            self._log(function, symbol, "erro")
            raise
        self._store(function, symbol, bars)
        self._log(function, symbol, "ok")
        return bars

    def stats(self, ticker: str, symbol: str) -> AssetStats:
        if not self._key:
            raise NoKey("a chave da Alpha Vantage não está configurada no bot")
        daily = self._fetch("TIME_SERIES_DAILY", symbol, "Time Series (Daily)",
                            {"outputsize": "compact"})
        weekly = self._fetch("TIME_SERIES_WEEKLY", symbol, "Weekly Time Series")
        return compute(ticker, symbol, daily, weekly)

    def cached_stats(self, ticker: str, symbol: str) -> AssetStats | None:
        """Só do cache válido (sem HTTP, sem cota, sem espera); None se faltar uma das séries."""
        daily = self._cached("TIME_SERIES_DAILY", symbol)
        weekly = self._cached("TIME_SERIES_WEEKLY", symbol)
        if daily is None or weekly is None:
            return None
        self._log("TIME_SERIES_DAILY", symbol, "cache")
        self._log("TIME_SERIES_WEEKLY", symbol, "cache")
        return compute(ticker, symbol, daily, weekly)


def default_client(conn: sqlite3.Connection, bucket: str) -> Client:
    """Cliente com a chave do ambiente e o HTTP de verdade. Estado só no banco (`conn`)."""
    return Client(load_key(), httpx_get, conn, bucket)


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


def collect(tickers: list[str], client: Client) -> tuple[list[AssetStats], list[str]]:
    """Busca cada ticker: (estatísticas, mensagens de erro já em português)."""
    stats: list[AssetStats] = []
    errors: list[str] = []
    stopped: MarketDataError | None = None   # limite do dia ou rajada: não chama mais a fonte
    missing: list[str] = []
    for raw in tickers:
        norm = normalize_ticker(raw)
        if norm is None:
            errors.append(f"{raw}: não parece um ticker válido.")
            continue
        try:
            if stopped is not None:   # depois da parada, só o cache válido (não gasta cota)
                hit = client.cached_stats(*norm)
                if hit is None:
                    missing.append(norm[0])
                else:
                    stats.append(hit)
                continue
            stats.append(client.stats(*norm))
        except NoKey as err:
            errors.append(f"Não consegui consultar a bolsa: {err}.")
            break
        except (LimitReached, Busy) as err:
            stopped = err
            missing.append(norm[0])
        except MarketDataError as err:
            errors.append(f"{norm[0]}: {err}.")
    if stopped is not None:
        msg = f"Não consegui consultar a bolsa: {stopped}."
        if missing:
            msg += f" Ficaram sem consulta: {', '.join(missing)}."
        errors.append(msg)
    return stats, errors


def analyze(tickers: list[str], client: Client) -> tuple[str, str]:
    return render(*collect(tickers, client))
