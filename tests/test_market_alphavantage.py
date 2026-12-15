"""Alpha Vantage: parse, cálculo, cache, limite diário e o calc 'ativo' do chat (sem rede)."""
import json
from datetime import date, datetime, timedelta

import pytest

from fin.calc import requests as rq
from fin.chat import claude_cli
from fin.market import alphavantage as av

KEY = "chave-de-teste-123"
END = date(2026, 12, 14)


def daily_payload(n=100, start=30.0, step=0.1):
    days, d = [], END
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    days.reverse()
    return {"Meta Data": {}, "Time Series (Daily)": {
        x.isoformat(): {"1. open": "1", "4. close": f"{start + i * step:.2f}"}
        for i, x in enumerate(days)}}


def weekly_payload(weeks=300, start=20.0, step=0.05):
    rows = {}
    for i in range(weeks):
        d = END - timedelta(weeks=weeks - 1 - i)
        rows[d.isoformat()] = {"4. close": f"{start + i * step + (1 if i % 2 else 0):.2f}"}
    return {"Weekly Time Series": rows}


class FakeHttp:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses

    def __call__(self, params):
        self.calls.append(dict(params))
        if self.responses is not None:
            return json.dumps(self.responses.pop(0)).encode()
        if params["function"] == "TIME_SERIES_DAILY":
            return json.dumps(daily_payload()).encode()
        return json.dumps(weekly_payload()).encode()


def client(http, **kw):
    return av.Client(KEY, http=http, sleep=lambda s: None, now=lambda: datetime(2026, 12, 15, 10), **kw)


@pytest.mark.parametrize("raw,expected", [
    ("petr4", ("PETR4", "PETR4.SAO")), ("BOVA11", ("BOVA11", "BOVA11.SAO")),
    ("PETR4.SA", ("PETR4", "PETR4.SAO")), ("knri11.sao", ("KNRI11", "KNRI11.SAO")),
    ("AAPL", ("AAPL", "AAPL")), ("brk-b", ("BRK-B", "BRK-B")),
])
def test_normalize_ticker(raw, expected):
    assert av.normalize_ticker(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "PETR4; rm -rf", "x" * 20, None, 4, "ABC.SAO"])
def test_normalize_rejects_garbage(raw):
    assert av.normalize_ticker(raw) is None


def test_parse_errors_are_safe_messages():
    with pytest.raises(av.LimitReached):
        av.parse(json.dumps({"Information": "25 requests per day"}).encode(), "Weekly Time Series")
    with pytest.raises(av.MarketDataError):
        av.parse(json.dumps({"Error Message": "Invalid API call"}).encode(), "Weekly Time Series")
    with pytest.raises(av.MarketDataError):
        av.parse(b"<html>", "Weekly Time Series")


def test_compute_returns_only_for_covered_periods():
    daily = av.parse(json.dumps(daily_payload()).encode(), "Time Series (Daily)")
    weekly = av.parse(json.dumps(weekly_payload(weeks=60)).encode(), "Weekly Time Series")
    s = av.compute("PETR4", "PETR4.SAO", daily, weekly)
    assert s.last_date == "2026-12-14" and s.currency == "BRL"
    assert s.last_close == pytest.approx(30.0 + 99 * 0.1)
    assert s.change_1d == pytest.approx((39.9 / 39.8 - 1) * 100)
    assert set(s.returns) == {"1 mês", "3 meses", "12 meses"}   # 60 semanas não cobrem 3 anos
    assert s.vol_1y is not None and s.vol_1y > 0
    assert s.max_drawdown_1y <= 0
    assert s.sma_50 == pytest.approx(sum(30.0 + i * 0.1 for i in range(50, 100)) / 50)


def test_client_two_calls_per_ticker_then_cache_and_key_only_in_params():
    http = FakeHttp()
    c = client(http)
    c.stats("PETR4", "PETR4.SAO")
    c.stats("PETR4", "PETR4.SAO")
    assert [p["function"] for p in http.calls] == ["TIME_SERIES_DAILY", "TIME_SERIES_WEEKLY"]
    assert http.calls[0]["outputsize"] == "compact" and http.calls[0]["apikey"] == KEY


def test_daily_limit_stops_before_spending_more():
    c = client(FakeHttp(), daily_limit=3)
    c.stats("PETR4", "PETR4.SAO")
    with pytest.raises(av.LimitReached):
        c.stats("VALE3", "VALE3.SAO")


def test_analyze_without_key_says_so_and_never_leaks():
    body, premises = av.analyze(["PETR4"], av.Client(None, http=FakeHttp()))
    assert "chave da Alpha Vantage não está configurada" in body and premises == ""


def test_analyze_renders_numbers_premises_and_bad_ticker():
    http = FakeHttp()
    body, premises = av.analyze(["PETR4", "IVV"], client(http))
    assert "PETR4 (BRL): fechamento R$ 39,90 em 2026-12-14" in body
    assert "IVV (USD)" in body and "Variação de preço" in body and "volatilidade" in body
    assert "Alpha Vantage" in premises and "não recomendação" in premises
    assert KEY not in body + premises


def test_analyze_limit_message_from_api():
    http = FakeHttp([{"Information": "limit"}])
    body, _ = av.analyze(["PETR4", "VALE3"], client(http))
    assert "limite diário" in body and len(http.calls) == 1   # não insiste no 2º ticker


def test_load_key_from_env_or_file(tmp_path):
    f = tmp_path / "k"
    f.write_text(" abc \n", encoding="utf-8")
    assert av.load_key({"ALPHAVANTAGE_API_KEY": "xyz"}) == "xyz"
    assert av.load_key({"ALPHAVANTAGE_API_KEY_FILE": str(f)}) == "abc"
    assert av.load_key({"ALPHAVANTAGE_API_KEY_FILE": str(tmp_path / "nada")}) is None
    assert av.load_key({}) is None


def test_key_does_not_reach_the_claude_subprocess():
    env = claude_cli.clean_env({"ALPHAVANTAGE_API_KEY": "x", "ALPHAVANTAGE_API_KEY_FILE": "y",
                                "PATH": "p"})
    assert env == {"PATH": "p"}


def test_calc_ativo_parse():
    ok = rq.parse_calc({"kind": "ativo", "tickers": ["petr4", "PETR4.SA", "IVV"]})
    assert ok == rq.CalcRequest("ativo", {"tickers": ["PETR4", "IVV"]})
    for bad in ({"kind": "ativo", "tickers": []}, {"kind": "ativo", "tickers": "PETR4"},
                {"kind": "ativo", "tickers": ["A", "B", "C", "D"]},
                {"kind": "ativo", "tickers": ["PETR4; drop"]}, {"kind": "ativo"},
                {"kind": "ativo", "tickers": ["PETR4"], "x": 1}):
        assert isinstance(rq.parse_calc(bad), rq.CalcError)


def test_calc_ativo_runs_without_market_cache(conn, monkeypatch):
    monkeypatch.setattr(av, "_default", client(FakeHttp()))
    res = rq.run(conn, rq.CalcRequest("ativo", {"tickers": ["BOVA11"]}), date(2026, 12, 15))
    assert "BOVA11 (BRL)" in res.body and res.premises.startswith("Premissas")


def test_burst_waits_and_retries_once():
    slept = []
    burst = {"Information": "Please consider spreading out your free API requests (1 request per second)."}
    http = FakeHttp([burst, daily_payload(), weekly_payload()])
    c = av.Client(KEY, http=http, sleep=slept.append, now=lambda: datetime(2026, 12, 15, 10))
    assert c.stats("IVV", "IVV").ticker == "IVV"
    assert len(http.calls) == 3 and av.BURST_WAIT in slept


def test_burst_twice_is_a_soft_error_not_daily_limit():
    burst = {"Information": "1 request per second"}
    body, _ = av.analyze(["IVV", "PETR4"], client(FakeHttp([burst, burst, daily_payload(),
                                                           weekly_payload()])))
    assert "pediu para esperar" in body and "PETR4 (BRL)" in body
