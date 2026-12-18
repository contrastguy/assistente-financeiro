"""Alpha Vantage: parse, cálculo, cota e cache no banco (E6–E9), calc 'ativo' e `fin ativo` (sem rede)."""
import json
import logging
import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest
from typer.testing import CliRunner

from fin.calc import requests as rq
from fin.chat import claude_cli
from fin.cli import app
from fin.db import connect, migrate
from fin.market import alphavantage as av
from fin.market import quota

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
    def __init__(self, responses=None, check=None):
        self.calls = []
        self.responses = responses
        self.check = check

    def __call__(self, params):
        if self.check:
            self.check()
        self.calls.append(dict(params))
        if self.responses:
            return json.dumps(self.responses.pop(0)).encode()
        if params["function"] == "TIME_SERIES_DAILY":
            return json.dumps(daily_payload()).encode()
        return json.dumps(weekly_payload()).encode()


class Clock:
    """Relógio falso: `sleep` avança o tempo (o intervalo entre chamadas fica no banco)."""
    def __init__(self, start=datetime(2026, 12, 15, 13, tzinfo=UTC), check=None):
        self.t, self.slept, self.check = start, [], check

    def now(self):
        return self.t

    def sleep(self, s):
        if self.check:
            self.check()
        self.slept.append(s)
        self.t += timedelta(seconds=s)


def client(http, conn, bucket="user", clock=None, key=KEY):
    clock = clock or Clock()
    return av.Client(key, http, conn, bucket, now=clock.now, sleep=clock.sleep)


def use_fake_http(monkeypatch, http, key=KEY):
    """Caminho de produção (`default_client`) com HTTP falso e sem esperar o intervalo de verdade."""
    monkeypatch.setenv("ALPHAVANTAGE_API_KEY", key)
    monkeypatch.delenv("ALPHAVANTAGE_API_KEY_FILE", raising=False)
    monkeypatch.setattr(av, "httpx_get", http)
    monkeypatch.setattr(quota, "MIN_INTERVAL_S", 0.0)
    return http


def other(tmp_path):
    """Segunda conexão no mesmo banco (outro processo: bot x `fin ativo`)."""
    return connect(tmp_path / "fin.db")


DAY = "2026-12-15"


def cache_rows(conn):
    return conn.execute("SELECT cache_key, fetched_at, body_json FROM api_cache"
                        " ORDER BY cache_key").fetchall()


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


def test_parse_note_with_prices_still_wins_over_the_prices():
    payload = {**weekly_payload(weeks=5), "Note": "25 requests per day"}
    with pytest.raises(av.LimitReached):
        av.parse(json.dumps(payload).encode(), "Weekly Time Series")
    payload = {**weekly_payload(weeks=5), "Information": "premium endpoint"}
    with pytest.raises(av.PremiumOnly):
        av.parse(json.dumps(payload).encode(), "Weekly Time Series")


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


def test_client_two_calls_per_ticker_then_cache_and_key_only_in_params(conn):
    http = FakeHttp()
    c = client(http, conn)
    c.stats("PETR4", "PETR4.SAO")
    c.stats("PETR4", "PETR4.SAO")
    assert [p["function"] for p in http.calls] == ["TIME_SERIES_DAILY", "TIME_SERIES_WEEKLY"]
    assert http.calls[0]["outputsize"] == "compact" and http.calls[0]["apikey"] == KEY
    assert quota.used(conn, "alphavantage", DAY) == 2


def test_client_rejects_unknown_bucket(conn):
    with pytest.raises(ValueError):
        av.Client(KEY, FakeHttp(), conn, "chat")


# E6: cota no banco, dividida entre processos e buckets; reinício não zera


def test_e6_quota_shared_between_connections_buckets_and_restarts(tmp_path, conn):
    agents = [quota.reserve(conn, "alphavantage", "agents", DAY) for _ in range(9)]
    assert agents == [True] * 8 + [False]                  # 9º pedido de agents recusado
    second = other(tmp_path)                               # outro processo, mesmo banco
    user = [quota.reserve(second, "alphavantage", "user", DAY) for _ in range(15)]
    assert user == [True] * 14 + [False]                   # user chama até 22 no total
    assert quota.used(conn, "alphavantage", DAY) == 22
    restarted = other(tmp_path)                            # reinício: conexão nova não zera
    assert not quota.reserve(restarted, "alphavantage", "user", DAY)
    assert quota.reserve(restarted, "alphavantage", "user", "2026-12-16")   # dia seguinte


def test_e6_two_clients_share_quota_and_new_client_does_not_reset(tmp_path, conn):
    http = FakeHttp()
    clock = Clock()                                        # mesmo PC: mesmo relógio
    bot = client(http, conn, "agents", clock=clock)
    for t in ("AAPL", "IVV", "MSFT", "SPY"):               # 4 ativos x 2 chamadas = 8 (teto agents)
        bot.stats(t, t)
    with pytest.raises(av.LimitReached, match="limite diário da fonte atingido, volto amanhã"):
        bot.stats("QQQ", "QQQ")
    assert len(http.calls) == 8
    cli_client = client(http, other(tmp_path), "user", clock=clock)     # `fin ativo` em outro processo
    for t in ("VTI", "VOO", "DIA", "GLD", "TLT", "XLF", "XLE"):   # +14 = 22
        cli_client.stats(t, t)
    restarted = client(http, other(tmp_path), "user", clock=clock)
    with pytest.raises(av.LimitReached):
        restarted.stats("XLK", "XLK")
    assert len(http.calls) == 22 and quota.used(conn, "alphavantage", DAY) == 22


def test_e6_unknown_provider_or_bucket_is_refused(conn):
    with pytest.raises(ValueError):
        quota.reserve(conn, "outra", "user", DAY)
    with pytest.raises(ValueError):
        quota.reserve(conn, "alphavantage", "chat", DAY)
    assert not conn.in_transaction


def test_quota_day_is_sao_paulo_local_date():
    assert quota.local_day(datetime(2026, 12, 16, 2, 30, tzinfo=UTC)) == "2026-12-15"
    assert quota.local_day(datetime(2026, 12, 16, 3, 0, tzinfo=UTC)) == "2026-12-16"


def test_quota_purges_rows_older_than_30_days(conn):
    conn.execute("INSERT INTO api_quota VALUES ('alphavantage', '2026-11-01', 'user', 3)")
    conn.execute("INSERT INTO api_quota VALUES ('alphavantage', '2026-11-20', 'user', 3)")
    conn.execute("INSERT INTO app_state(key, value) VALUES ('av_exhausted:2026-11-01', 'x')")
    conn.execute("INSERT INTO app_state(key, value) VALUES ('av_exhausted:2026-11-20', 'x')")
    conn.execute("INSERT INTO app_state(key, value) VALUES ('outra_chave', 'x')")
    conn.commit()
    assert quota.reserve(conn, "alphavantage", "user", DAY)
    days = [r[0] for r in conn.execute("SELECT day FROM api_quota ORDER BY day")]
    keys = {r[0] for r in conn.execute("SELECT key FROM app_state")}
    assert days == ["2026-11-20", DAY]
    assert "av_exhausted:2026-11-01" not in keys and {"av_exhausted:2026-11-20", "outra_chave"} <= keys


# E7: Note/Information conta 1 chamada, esgota o dia e não entra no cache


def test_e7_note_counts_one_call_blocks_the_day_and_is_not_cached(tmp_path, conn):
    clock = Clock()
    http = FakeHttp([{"Note": "Thank you for using Alpha Vantage! 25 requests per day."}])
    body, _ = av.analyze(["PETR4", "VALE3"], client(http, conn, clock=clock))
    assert "limite diário da fonte atingido, volto amanhã" in body
    assert len(http.calls) == 1 and quota.used(conn, "alphavantage", DAY) == 1
    assert quota.is_exhausted(conn, DAY) and cache_rows(conn) == []
    for bucket in ("user", "agents"):                       # ninguém chama de novo hoje
        with pytest.raises(av.LimitReached):
            client(http, other(tmp_path), bucket, clock=clock).stats("IVV", "IVV")
    assert len(http.calls) == 1
    clock.t += timedelta(days=1)                            # dia seguinte (São Paulo) volta
    assert client(http, conn, clock=clock).stats("IVV", "IVV").ticker == "IVV"


DAILY_NOTE = ("We have detected your API key as chave-de-teste-123 and our standard API rate limit "
              "is 25 requests per day. Please subscribe to any of the premium plans at "
              "https://www.alphavantage.co/premium/ to instantly remove all daily rate limits.")
# aviso real de rajada, como aparece em relatos públicos (beancount/beanprice#124 e
# maxbaun/stock-ticker-challenge#31); os trechos entre as partes citadas foram completados aqui
BURST_NOTE = ("Thank you for using Alpha Vantage! Please consider spreading out your free API requests "
              "more sparingly (1 request per second). You may subscribe to any of the premium plans at "
              "https://www.alphavantage.co/premium/ to lift the free key rate limit (25 requests per "
              "day), raise the per-second burst limit, and enable all the premium endpoints we offer.")
SHORT_BURST_NOTE = ("Thank you for using Alpha Vantage! Please consider spreading out your free API "
                    "requests more sparingly (1 request per second). You may subscribe to any of the "
                    "premium plans.")
PREMIUM_NOTE = ("Thank you for using Alpha Vantage! The outputsize=full parameter value is a premium "
                "feature for the TIME_SERIES_DAILY endpoint. You may subscribe to any of the premium plans.")


@pytest.mark.parametrize("text,category", [
    (DAILY_NOTE, "diario"),
    ("Our standard API call frequency is 25 REQUESTS PER DAY.", "diario"),
    ("Daily limit reached.", "diario"),
    (BURST_NOTE, "rajada"),                                      # real: cita "25 requests per day"
    (SHORT_BURST_NOTE, "rajada"),
    ("Raise the PER-SECOND limit.", "rajada"),
    ("Our standard API call frequency is 5 calls PER MINUTE.", "rajada"),
    ("Please use a higher API call frequency plan.", "rajada"),
    ("Burst detected.", "rajada"),
    (PREMIUM_NOTE, "premium"),
    ("5 calls per minute and 500 calls per day", "diario"),      # misto: vale o mais restritivo
    ("Something new from the API.", "desconhecido"),
])
def test_m1_notice_categories(text, category):
    assert av.classify_notice(text) == category


@pytest.mark.parametrize("note,err,msg", [
    (BURST_NOTE, av.Busy, "muitas consultas seguidas, tente de novo em instantes"),
    (PREMIUM_NOTE, av.PremiumOnly, "essa consulta não está disponível na chave grátis"),
])
def test_m1_burst_and_premium_count_the_call_but_do_not_exhaust_or_cache(conn, note, err, msg):
    http = FakeHttp([{"Information": note}])
    clock = Clock()
    with pytest.raises(err, match=msg):
        client(http, conn, clock=clock).stats("IVV", "IVV")
    assert quota.used(conn, "alphavantage", DAY) == 1             # a chamada reservada conta
    assert not quota.is_exhausted(conn, DAY) and cache_rows(conn) == []
    assert not conn.execute("SELECT 1 FROM app_state WHERE key LIKE 'av_exhausted:%'").fetchone()
    assert client(http, conn, clock=clock).stats("SPY", "SPY").ticker == "SPY"   # o dia segue


def test_m1_burst_stops_the_batch_premium_only_skips_that_ticker(conn):
    body, _ = av.analyze(["IVV", "PETR4"], client(FakeHttp([{"Note": BURST_NOTE}]), conn))
    assert "muitas consultas seguidas" in body and "PETR4 (BRL)" not in body
    http = FakeHttp([{"Information": PREMIUM_NOTE}])
    body, _ = av.analyze(["IVV", "PETR4"], client(http, conn))
    assert "IVV: essa consulta não está disponível na chave grátis" in body and "PETR4 (BRL)" in body


def test_m1_daily_and_mixed_notes_exhaust_the_day(conn):
    http = FakeHttp([{"Note": "5 calls per minute and 500 calls per day"}])
    with pytest.raises(av.LimitReached) as info:
        client(http, conn).stats("IVV", "IVV")
    assert info.value.category == "diario" and quota.is_exhausted(conn, DAY)
    assert cache_rows(conn) == []


def test_m1_unknown_notice_exhausts_and_logs_category_and_short_redacted_text(conn, caplog):
    caplog.set_level(logging.DEBUG, logger="fin")
    text = ("Unexpected notice for API key as " + KEY + " see https://www.alphavantage.co/query?"
            "apikey=" + KEY + " " + "x" * 200)
    with pytest.raises(av.LimitReached) as info:
        client(FakeHttp([{"Information": text}]), conn).stats("IVV", "IVV")
    assert info.value.category == "desconhecido" and quota.is_exhausted(conn, DAY)
    assert "status=esgotado-desconhecido" in caplog.text and cache_rows(conn) == []
    warn = next(r.getMessage() for r in caplog.records if "aviso desconhecido" in r.getMessage())
    snippet = warn.split("limite diário: ", 1)[1]
    assert len(snippet) <= av.NOTICE_LOG_CHARS and "Unexpected notice" in snippet
    assert KEY not in caplog.text and "alphavantage.co" not in caplog.text


def test_m1_daily_note_with_the_key_never_reaches_the_log(conn, caplog):
    caplog.set_level(logging.DEBUG, logger="fin")
    with pytest.raises(av.LimitReached):
        client(FakeHttp([{"Note": DAILY_NOTE}]), conn).stats("IVV", "IVV")
    assert KEY not in caplog.text and "status=esgotado-diario" in caplog.text


def test_b1_bug_in_parse_is_not_masked_as_network_failure(conn, monkeypatch):
    def boom(payload, key):
        raise ZeroDivisionError("bug no parse")
    monkeypatch.setattr(av, "_series", boom)
    with pytest.raises(ZeroDivisionError):
        client(FakeHttp(), conn).stats("IVV", "IVV")


def test_error_message_counts_the_call_and_is_not_cached(conn):
    http = FakeHttp([{"Error Message": "Invalid API call"}])
    body, _ = av.analyze(["ZZZZ"], client(http, conn))
    assert "ticker não encontrado" in body
    assert quota.used(conn, "alphavantage", DAY) == 1 and cache_rows(conn) == []
    assert not quota.is_exhausted(conn, DAY)


# E8: cache no banco, mesmo ticker dentro da validade = sem HTTP novo


def test_e8_same_ticker_twice_is_one_http_per_series_even_from_another_process(tmp_path, conn):
    http = FakeHttp()
    clock = Clock()
    client(http, conn, clock=clock).stats("PETR4", "PETR4.SAO")
    clock.t += timedelta(hours=5)
    again = client(http, other(tmp_path), clock=clock).stats("PETR4", "PETR4.SAO")
    assert again.ticker == "PETR4" and len(http.calls) == 2
    keys = [r[0] for r in cache_rows(conn)]
    assert keys == ["TIME_SERIES_DAILY:PETR4.SAO", "TIME_SERIES_WEEKLY:PETR4.SAO"]


def test_e8_validity_is_6h_daily_and_7d_weekly_for_us_only(conn):
    http = FakeHttp()
    clock = Clock()
    c = client(http, conn, clock=clock)
    c.stats("IVV", "IVV")
    c.stats("PETR4", "PETR4.SAO")
    clock.t += timedelta(hours=6, minutes=1)
    http.calls.clear()
    c.stats("IVV", "IVV")
    c.stats("PETR4", "PETR4.SAO")
    assert [(p["function"], p["symbol"]) for p in http.calls] == [
        ("TIME_SERIES_DAILY", "IVV"),                 # semanal dos EUA ainda vale (7 dias)
        ("TIME_SERIES_DAILY", "PETR4.SAO"), ("TIME_SERIES_WEEKLY", "PETR4.SAO")]
    clock.t += timedelta(days=7)
    http.calls.clear()
    c.stats("IVV", "IVV")
    assert [p["function"] for p in http.calls] == ["TIME_SERIES_DAILY", "TIME_SERIES_WEEKLY"]


def test_e8_broken_cache_row_is_fetched_again(conn):
    conn.execute("INSERT INTO api_cache VALUES ('alphavantage', 'TIME_SERIES_DAILY:IVV', "
                 "'2026-12-15T12:00:00.000+00:00', 'não é json')")
    conn.commit()
    http = FakeHttp()
    client(http, conn).stats("IVV", "IVV")
    assert len(http.calls) == 2


# E9: nenhuma trava nem transação presa durante o HTTP ou a espera do intervalo


def test_e9_no_lock_held_during_http_or_wait(tmp_path, conn):
    seen = []

    def nothing_held():
        assert not conn.in_transaction
        probe = sqlite3.connect(tmp_path / "fin.db", timeout=0)   # outro processo escreveria já
        try:
            probe.execute("BEGIN IMMEDIATE")
            probe.rollback()
        finally:
            probe.close()
        seen.append(1)

    clock = Clock(check=nothing_held)
    c = client(FakeHttp(check=nothing_held), conn, clock=clock)
    assert not hasattr(c, "_lock")
    conn.execute("INSERT INTO app_state(key, value) VALUES ('pendente', 'x')")   # escrita do chamador
    c.stats("IVV", "IVV")
    c.stats("PETR4", "PETR4.SAO")
    assert clock.slept and len(seen) == 4 + len(clock.slept)   # 4 HTTP + cada espera conferidos
    assert conn.execute("SELECT 1 FROM app_state WHERE key = 'pendente'").fetchone()


def test_e9_interval_is_shared_between_processes(tmp_path, conn):
    clock = Clock()
    client(FakeHttp(), conn, clock=clock).stats("IVV", "IVV")
    second = Clock(start=clock.t)
    client(FakeHttp(), other(tmp_path), clock=second).stats("SPY", "SPY")
    assert second.slept and second.slept[0] == pytest.approx(quota.MIN_INTERVAL_S)


def test_e9_interval_wait_has_a_ceiling(conn):
    conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?)",
                 (quota.LAST_CALL_KEY, "2026-12-15T13:00:00.000+00:00"))
    conn.commit()
    frozen = Clock()
    frozen.sleep = lambda s: frozen.slept.append(s)          # relógio parado: nunca libera
    c = av.Client(KEY, FakeHttp(), conn, "user", now=frozen.now, sleep=frozen.sleep)
    with pytest.raises(av.Busy, match="muitas consultas seguidas"):
        c.stats("IVV", "IVV")
    assert sum(frozen.slept) >= av.MAX_WAIT_S and quota.used(conn, "alphavantage", DAY) == 0


def test_b2_interval_ceiling_stops_the_batch_once(conn):
    clock = Clock()
    client(FakeHttp(), conn, clock=clock).stats("QQQ", "QQQ")        # QQQ com cache válido
    frozen = Clock(start=clock.t)
    conn.execute("UPDATE app_state SET value = ? WHERE key = ?",
                 (quota._iso(frozen.t), quota.LAST_CALL_KEY))       # outro processo acabou de chamar
    conn.commit()
    frozen.sleep = lambda s: frozen.slept.append(s)          # relógio parado: o intervalo não libera
    http = FakeHttp()
    c = av.Client(KEY, http, conn, "user", now=frozen.now, sleep=frozen.sleep)
    body, _ = av.analyze(["IVV", "SPY", "QQQ"], c)
    assert av.MAX_WAIT_S <= sum(frozen.slept) < 2 * av.MAX_WAIT_S     # esperou 1 vez, não 3
    assert http.calls == [] and "QQQ (USD)" in body
    assert "Ficaram sem consulta: IVV, SPY." in body and not quota.is_exhausted(conn, DAY)


def test_e9_clock_that_went_back_does_not_block_the_source(conn):
    conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?)",
                 (quota.LAST_CALL_KEY, "2026-12-15T15:00:00.000+00:00"))   # 2 h no "futuro"
    conn.commit()
    clock = Clock()
    client(FakeHttp(), conn, clock=clock).stats("IVV", "IVV")
    assert clock.slept == [pytest.approx(quota.MIN_INTERVAL_S)]   # só a 2ª chamada esperou
    assert quota.used(conn, "alphavantage", DAY) == 2


def test_busy_database_refuses_without_calling_the_source(tmp_path, conn):
    blocker = sqlite3.connect(tmp_path / "fin.db")
    blocker.execute("BEGIN IMMEDIATE")
    conn.execute("PRAGMA busy_timeout=0")
    http = FakeHttp()
    try:
        with pytest.raises(av.MarketDataError, match="banco do bot estava ocupado"):
            client(http, conn).stats("IVV", "IVV")
    finally:
        blocker.rollback()
        blocker.close()
    assert http.calls == [] and not conn.in_transaction


# chave da Alpha Vantage: nunca em log, exceção ou cache


def test_key_never_in_log_exception_or_cache(conn, caplog):
    caplog.set_level(logging.DEBUG, logger="fin")

    def leaky(params):
        raise RuntimeError(f"GET https://www.alphavantage.co/query?apikey={params['apikey']}")

    with pytest.raises(av.MarketDataError) as info:
        client(leaky, conn).stats("IVV", "IVV")
    assert KEY not in str(info.value) and info.value.__suppress_context__
    assert quota.used(conn, "alphavantage", DAY) == 1        # a chamada reservada conta
    client(FakeHttp(), conn).stats("PETR4", "PETR4.SAO")
    stored = "".join(f"{k}{f}{b}" for k, f, b in cache_rows(conn))
    state = "".join(r[0] + r[1] for r in conn.execute("SELECT key, value FROM app_state"))
    assert KEY not in caplog.text + stored + state
    assert "TIME_SERIES_DAILY PETR4.SAO bucket=user status=ok" in caplog.text
    assert "alphavantage.co" not in caplog.text


def test_analyze_without_key_says_so_and_never_leaks(conn):
    http = FakeHttp()
    body, premises = av.analyze(["PETR4"], client(http, conn, key=None))
    assert "chave da Alpha Vantage não está configurada" in body and premises == ""
    assert http.calls == [] and quota.used(conn, "alphavantage", DAY) == 0


def test_analyze_renders_numbers_premises_and_bad_ticker(conn):
    body, premises = av.analyze(["PETR4", "IVV"], client(FakeHttp(), conn))
    assert "PETR4 (BRL): fechamento R$ 39,90 em 2026-12-14" in body
    assert "IVV (USD)" in body and "Variação de preço" in body and "volatilidade" in body
    assert "Alpha Vantage" in premises and "não recomendação" in premises
    assert KEY not in body + premises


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


def test_calc_ativo_uses_the_db_quota_in_the_user_bucket(conn, monkeypatch):
    http = use_fake_http(monkeypatch, FakeHttp())
    res = rq.run(conn, rq.CalcRequest("ativo", {"tickers": ["BOVA11"]}), date(2026, 12, 15))
    assert "BOVA11 (BRL)" in res.body and res.premises.startswith("Premissas")
    day = quota.local_day(datetime.now(UTC))
    rows = conn.execute("SELECT bucket, calls FROM api_quota WHERE day = ?", (day,)).fetchall()
    assert len(http.calls) == 2 and [tuple(r) for r in rows] == [("user", 2)]


def test_fin_ativo_cli_shares_quota_and_cache_through_the_db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)   # nenhum .env real é lido
    path = tmp_path / "dados" / "fin.db"
    monkeypatch.setenv("FIN_DB_PATH", str(path))
    http = use_fake_http(monkeypatch, FakeHttp())
    runner = CliRunner()
    first = runner.invoke(app, ["ativo", "IVV"])
    second = runner.invoke(app, ["ativo", "IVV"])        # outro processo: cache do banco
    assert first.exit_code == 0 and second.exit_code == 0, first.output + second.output
    assert "IVV (USD)" in second.stdout and KEY not in first.output + second.output
    assert len(http.calls) == 2
    c = connect(path)
    migrate(c)
    assert quota.used(c, "alphavantage", quota.local_day(datetime.now(UTC))) == 2
    c.close()


@pytest.mark.parametrize("text", [
    "api_key=SEGREDO1 invalid", "apikey: SEGREDO1 invalid", "API key is SEGREDO1 invalid",
    "your key as SEGREDO1 invalid", "We have detected your API key as SEGREDO1 invalid",
    "api-key: SEGREDO1 invalid", "KEY=SEGREDO1 invalid", "API key as: SEGREDO1 invalid",
    "API key is: SEGREDO1 invalid", '{"apikey": "SEGREDO1", "x": 1} invalid',
    "my_api_key=SEGREDO1 invalid",
])
def test_b1_redact_key_hint_variants(text):
    out = av._redact(text, None)
    assert "SEGREDO1" not in out and "<chave>" in out and out.endswith("invalid")


def test_b2_stop_names_the_missing_tickers_and_serves_the_rest_from_cache(conn):
    clock = Clock()
    client(FakeHttp(), conn, clock=clock).stats("QQQ", "QQQ")        # QQQ já tem cache válido
    http = FakeHttp([daily_payload(), weekly_payload(), {"Note": BURST_NOTE}])
    body, _ = av.analyze(["IVV", "SPY", "QQQ", "PETR4"], client(http, conn, clock=clock))
    assert len(http.calls) == 3                                      # IVV (2) + SPY (rajada)
    assert "IVV (USD)" in body and "QQQ (USD)" in body and "SPY (USD)" not in body
    assert ("Não consegui consultar a bolsa: muitas consultas seguidas, tente de novo em instantes."
            " Ficaram sem consulta: SPY, PETR4.") in body
    assert not quota.is_exhausted(conn, DAY)


def test_b2_daily_limit_also_serves_cache_without_calling(conn):
    clock = Clock()
    client(FakeHttp(), conn, clock=clock).stats("SPY", "SPY")
    http = FakeHttp([{"Note": "25 requests per day"}])
    body, _ = av.analyze(["IVV", "SPY"], client(http, conn, clock=clock))
    assert len(http.calls) == 1 and "SPY (USD)" in body
    assert "Ficaram sem consulta: IVV." in body and quota.is_exhausted(conn, DAY)


def test_b1_redact_does_not_eat_the_next_word_without_a_separator():
    assert av._redact("Invalid API key and try again.", None) == "Invalid API key and try again."
