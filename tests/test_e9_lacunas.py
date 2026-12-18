"""E9.0 T7: caminhos de erro e bordas que a suíte ainda não exercitava (cota, Alpha Vantage,
migrações, batimento e config). Sem rede, sem o banco real: tudo em tmp_path."""
import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from fin import config, db
from fin.config import ConfigError
from fin.db import connect, migrate
from fin.market import alphavantage as av
from fin.market import quota
from fin.ops import heartbeat

from test_market_alphavantage import DAY, KEY, FakeHttp, client

NOW = datetime(2026, 12, 15, 13, tzinfo=UTC)


# ---------------------------------------------------------------- quota

def test_local_day_without_timezone_is_read_as_utc():
    # 01:00 UTC ainda é o dia anterior em São Paulo
    assert quota.local_day(datetime(2026, 12, 15, 1)) == "2026-12-14"


def test_exhausted_day_blocks_reserve_and_naive_now_is_stored_as_utc(conn):
    quota.mark_exhausted(conn, DAY, datetime(2026, 12, 15, 13))
    value = conn.execute("SELECT value FROM app_state WHERE key = ?",
                         (quota.EXHAUSTED_PREFIX + DAY,)).fetchone()[0]
    assert value.endswith("+00:00")
    assert quota.reserve(conn, quota.PROVIDER, "user", DAY) is False
    assert quota.used(conn, quota.PROVIDER, DAY) == 0


def test_garbage_last_call_stamp_counts_as_no_previous_call(conn):
    conn.execute("INSERT INTO app_state(key, value) VALUES (?, 'lixo')", (quota.LAST_CALL_KEY,))
    conn.commit()
    slot = quota.acquire(conn, "user", NOW)
    assert slot.granted and slot.wait_s == 0
    assert quota.used(conn, quota.PROVIDER, DAY) == 1


# ---------------------------------------------------------------- Alpha Vantage: HTTP e parse

class _Resp:
    content = b'{"ok": 1}'

    def raise_for_status(self):
        return None


def test_httpx_get_returns_the_body(monkeypatch):
    seen = {}

    def fake_get(url, **kw):
        seen.update(kw)
        return _Resp()
    monkeypatch.setattr(httpx, "get", fake_get)
    assert av.httpx_get({"function": "X", "apikey": KEY}) == b'{"ok": 1}'
    assert seen["params"]["apikey"] == KEY and seen["timeout"] == 30


def test_httpx_error_never_carries_the_url_or_the_key(monkeypatch):
    def boom(url, **kw):
        raise httpx.ConnectError(f"falhou {url}?apikey={KEY}")
    monkeypatch.setattr(httpx, "get", boom)
    with pytest.raises(av.MarketDataError) as info:
        av.httpx_get({"function": "X", "apikey": KEY})
    assert KEY not in str(info.value) and "http" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_parse_rejects_json_that_is_not_an_object():
    with pytest.raises(av.MarketDataError, match="ilegível"):
        av.parse(b"[1, 2]", "Time Series (Daily)")


def test_parse_without_the_series_key_has_no_prices():
    with pytest.raises(av.MarketDataError, match="não devolveu preços"):
        av.parse(b'{"Meta Data": {}}', "Time Series (Daily)")


def test_parse_skips_bad_rows_and_non_positive_closes():
    raw = (b'{"S": {"2026-12-01": {"4. close": "x"}, "nope": {"4. close": "1"},'
           b' "2026-12-02": {"4. close": "0"}, "2026-12-04": "linha", "2026-12-03": {"4. close": "10"}}}')
    assert av.parse(raw, "S") == [av.Bar("2026-12-03", 10.0)]


# ---------------------------------------------------------------- cálculo e texto

def test_short_history_uses_the_newest_weekly_close_and_renders_only_what_exists():
    daily = [av.Bar(f"2026-12-{d:02d}", 10.0 + d) for d in (4, 7, 8, 9, 10)]
    weekly = [av.Bar(f"2026-{m:02d}-{d:02d}", 9.0 + i)
              for i, (m, d) in enumerate([(10, 12), (10, 19), (10, 26), (11, 2), (11, 9), (11, 16),
                                          (11, 23), (11, 30), (12, 7), (12, 14)])]
    s = av.compute("PETR4", "PETR4.SAO", daily, weekly)
    assert (s.last_date, s.last_close) == ("2026-12-14", 18.0)   # semanal mais nova que o diário
    assert s.returns == {} and s.vol_1y is None and s.sma_50 is None and s.weeks == 10
    body, premises = av.render([s], [])
    assert "Histórico curto: só 10 semanas" in body
    assert "Variação de preço" not in body and "52 semanas" not in body and "Média" not in body
    assert "2026-12-14" in premises


# ---------------------------------------------------------------- Alpha Vantage: banco com problema

def test_cache_table_missing_only_warns_and_the_data_still_comes(conn, caplog):
    conn.execute("DROP TABLE api_cache")
    conn.commit()
    http = FakeHttp()
    with caplog.at_level(logging.WARNING, logger="fin.market.alphavantage"):
        stats = client(http, conn).stats("PETR4", "PETR4.SAO")
    assert stats.ticker == "PETR4" and len(http.calls) == 2
    text = caplog.text
    assert "cache da Alpha Vantage ilegível (OperationalError)" in text
    assert "não gravei o cache da Alpha Vantage (OperationalError)" in text
    assert KEY not in text
    assert not conn.in_transaction


def test_note_is_still_limit_reached_when_the_exhausted_day_cannot_be_saved(conn, monkeypatch, caplog):
    def locked(*a, **kw):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(quota, "mark_exhausted", locked)
    http = FakeHttp(responses=[{"Information": "limite de 25 requests per day"}])
    with caplog.at_level(logging.WARNING, logger="fin.market.alphavantage"), \
            pytest.raises(av.LimitReached):
        client(http, conn).stats("PETR4", "PETR4.SAO")
    assert "não gravei o dia esgotado da Alpha Vantage (OperationalError)" in caplog.text


def test_market_error_from_the_http_layer_goes_up_as_is(conn):
    def http(params):
        raise av.MarketDataError("a Alpha Vantage não respondeu")
    with pytest.raises(av.MarketDataError, match="não respondeu"):
        client(http, conn).stats("PETR4", "PETR4.SAO")
    assert quota.used(conn, quota.PROVIDER, DAY) == 1   # a reserva já contou


# ---------------------------------------------------------------- batimento

def test_heartbeat_parse_ignores_garbage():
    assert heartbeat._parse("ontem à noite") is None
    assert heartbeat._parse("") is None


def test_on_start_commits_a_pending_write_before_its_own_transaction(conn, tmp_path):
    conn.execute("INSERT INTO app_state(key, value) VALUES ('pendente', '1')")
    assert conn.in_transaction
    assert heartbeat.on_start(conn, NOW) is None   # banco sem batimento anterior: sem aviso
    other = connect(tmp_path / "fin.db")
    try:
        keys = {r[0] for r in other.execute("SELECT key FROM app_state")}
    finally:
        other.close()
    assert {"pendente", heartbeat.HEARTBEAT_KEY} <= keys


# ---------------------------------------------------------------- config

def test_relative_backup_dir_is_rejected():
    with pytest.raises(ConfigError, match="absoluto"):
        config.load_backup_dir({"FIN_BACKUP_DIR": "Backups\\fin"})


def test_backup_dir_default_and_absolute(tmp_path):
    assert config.load_backup_dir({}) == Path(config.DEFAULT_BACKUP_DIR)
    assert config.load_backup_dir({"FIN_BACKUP_DIR": f"  {tmp_path}  "}) == tmp_path


# ---------------------------------------------------------------- migrações

def _baks(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir() if ".bak-pre-" in p.name)


def test_backup_of_an_in_memory_database_does_nothing():
    mem = sqlite3.connect(":memory:")
    try:
        assert db._backup(mem, "x") is None
    finally:
        mem.close()


def test_failed_backup_removes_the_partial_file_and_raises(conn, tmp_path, monkeypatch):
    class Broken:
        closed = False

        def close(self):
            self.closed = True
    made = []

    def fake_open(path):
        path.write_bytes(b"parcial")
        made.append(Broken())
        return made[-1]
    monkeypatch.setattr(db, "_open_backup", fake_open)
    with pytest.raises(TypeError):   # conn.backup recusa um alvo que não é conexão
        db._backup(conn, "teste")
    assert made[0].closed
    assert _baks(tmp_path) == []


def test_migration_finished_by_another_process_is_not_run_twice(conn, tmp_path, monkeypatch):
    """O outro processo termina a migração enquanto este espera o BEGIN IMMEDIATE: este faz o
    backup (ainda via v1), mas não roda o passo nem grava a versão de novo."""
    versions = iter([1])
    real = db._version
    monkeypatch.setattr(db, "_version", lambda c: next(versions, None) or real(c))
    steps = []
    monkeypatch.setattr(db, "MIGRATIONS", ((2, "e9-0-base", lambda c: steps.append(1)),))
    before = conn.execute("SELECT count(*) FROM schema_version").fetchone()[0]
    db._run_migrations(conn, backed_up=None)
    assert steps == []
    assert conn.execute("SELECT count(*) FROM schema_version").fetchone()[0] == before
    assert len(_baks(tmp_path)) == 1 and _baks(tmp_path)[0].startswith("fin.db.bak-pre-e9-0-base-")
    assert not conn.in_transaction


def test_migrate_is_idempotent_on_a_current_database(conn, tmp_path):
    migrate(conn)
    migrate(conn)
    assert db._version(conn) == db.SCHEMA_VERSION and _baks(tmp_path) == []


def test_settings_with_only_blank_item_ids_are_rejected():
    with pytest.raises(ConfigError, match="PLUGGY_ITEM_IDS"):
        config.load_settings({"PLUGGY_CLIENT_ID": "a", "PLUGGY_CLIENT_SECRET": "b",
                              "PLUGGY_ITEM_IDS": " , "})
