"""Batimento do bot, aviso "voltei" e catch-up do fin-sync (E9.0 T5; E11, E12). Sem schtasks real."""
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fin.ops import heartbeat as hb
from fin.singleton import InstanceLock

UTC = timezone.utc
TEN_AM = datetime(2026, 12, 15, 13, 0, tzinfo=UTC)          # 10:00 em São Paulo
ELEVEN_PM = datetime(2026, 12, 16, 2, 0, tzinfo=UTC)        # 23:00 em São Paulo (15/12)


def state(conn, key):
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_state(conn, key, when):
    conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?)"
                 " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, hb._iso(when)))
    conn.commit()


def outbox(conn):
    return [tuple(r) for r in conn.execute("SELECT text, not_before, urgency, source, format, expires_at, sent_at"
                        " FROM outbox ORDER BY id").fetchall()]


def sync_run(conn, finished, ok=1, item="item-1"):
    conn.execute("INSERT INTO sync_runs(item_id, started_at, finished_at, ok, message)"
                 " VALUES (?, ?, ?, ?, 'x')", (item, hb._iso(finished), hb._iso(finished), ok))
    conn.commit()


class Runner:
    """Executor falso do `schtasks /Run`: conta os disparos e confere que não há transação aberta."""
    def __init__(self, conn, result=True, error=None):
        self.conn, self.result, self.error, self.calls = conn, result, error, 0

    def __call__(self):
        assert not self.conn.in_transaction
        self.calls += 1
        if self.error:
            raise self.error
        return self.result


# --- batimento ---

def test_beat_writes_at_most_once_a_minute(conn):
    assert hb.beat(conn, TEN_AM) and state(conn, hb.HEARTBEAT_KEY) == "2026-12-15T13:00:00+00:00"
    assert not hb.beat(conn, TEN_AM + timedelta(seconds=59))
    assert state(conn, hb.HEARTBEAT_KEY) == "2026-12-15T13:00:00+00:00"
    assert hb.beat(conn, TEN_AM + timedelta(seconds=60))
    assert not conn.in_transaction


def test_beat_in_the_future_is_rewritten(conn):
    set_state(conn, hb.HEARTBEAT_KEY, TEN_AM + timedelta(hours=2))   # o relógio voltou
    assert hb.beat(conn, TEN_AM) and state(conn, hb.HEARTBEAT_KEY) == hb._iso(TEN_AM)


# --- E11: aviso "voltei" ---

def test_e11_away_31_min_queues_one_notice_now(conn):
    set_state(conn, hb.HEARTBEAT_KEY, TEN_AM - timedelta(minutes=31))
    assert hb.on_start(conn, TEN_AM) == "Fiquei fora das 09:29 às 10:00."
    assert outbox(conn) == [("Fiquei fora das 09:29 às 10:00.", hb._iso(TEN_AM), "immediate",
                             "sistema", "text", None, None)]
    assert state(conn, hb.HEARTBEAT_KEY) == hb._iso(TEN_AM) and not conn.in_transaction
    assert hb.on_start(conn, TEN_AM + timedelta(minutes=1)) is None   # reinício logo depois
    assert len(outbox(conn)) == 1


def test_e11_away_29_min_says_nothing(conn):
    set_state(conn, hb.HEARTBEAT_KEY, TEN_AM - timedelta(minutes=29))
    assert hb.on_start(conn, TEN_AM) is None
    assert outbox(conn) == [] and state(conn, hb.HEARTBEAT_KEY) == hb._iso(TEN_AM)


def test_e11_exactly_30_min_says_nothing(conn):
    set_state(conn, hb.HEARTBEAT_KEY, TEN_AM - timedelta(minutes=30))
    assert hb.on_start(conn, TEN_AM) is None


def test_e11_at_23h_waits_until_7am(conn):
    set_state(conn, hb.HEARTBEAT_KEY, ELEVEN_PM - timedelta(hours=5))
    assert hb.on_start(conn, ELEVEN_PM) == "Fiquei fora das 18:00 às 23:00."
    assert outbox(conn)[0][1] == "2026-12-16T10:00:00+00:00"              # 07:00 de 16/12


def test_next_allowed_after_midnight_is_the_same_day_7am():
    three_am = datetime(2026, 12, 16, 6, 0, tzinfo=UTC)                    # 03:00 local
    assert hb.next_allowed(three_am) == datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    assert hb.next_allowed(TEN_AM) == TEN_AM


def test_e11_more_than_a_day_away_names_the_dates(conn):
    set_state(conn, hb.HEARTBEAT_KEY, TEN_AM - timedelta(days=2, hours=1))
    assert hb.on_start(conn, TEN_AM) == "Fiquei fora das 09:00 de 13/12 às 10:00 de 15/12."


def test_e11_new_database_or_future_beat_says_nothing(conn):
    assert hb.on_start(conn, TEN_AM) is None and outbox(conn) == []
    set_state(conn, hb.HEARTBEAT_KEY, TEN_AM + timedelta(hours=3))
    assert hb.on_start(conn, TEN_AM) is None and outbox(conn) == []
    assert state(conn, hb.HEARTBEAT_KEY) == hb._iso(TEN_AM)


def test_on_start_commits_pending_writes_and_rolls_back_on_error(conn, monkeypatch):
    set_state(conn, hb.HEARTBEAT_KEY, TEN_AM - timedelta(hours=1))

    def boom(*a):
        raise RuntimeError("texto")
    monkeypatch.setattr(hb, "away_text", boom)
    with pytest.raises(RuntimeError):
        hb.on_start(conn, TEN_AM)
    assert not conn.in_transaction and outbox(conn) == []
    assert state(conn, hb.HEARTBEAT_KEY) == hb._iso(TEN_AM - timedelta(hours=1))   # nada gravado


# --- E12: catch-up do fin-sync ---

def test_e12_stale_sync_fires_once_then_not_within_6h(conn, caplog):
    caplog.set_level(logging.INFO, logger="fin.ops.heartbeat")
    sync_run(conn, TEN_AM - timedelta(hours=27))
    run = Runner(conn)
    assert hb.maybe_catchup(conn, TEN_AM, run) and run.calls == 1
    assert state(conn, hb.CATCHUP_KEY) == hb._iso(TEN_AM)
    assert not hb.maybe_catchup(conn, TEN_AM + timedelta(hours=2), run) and run.calls == 1
    assert hb.maybe_catchup(conn, TEN_AM + timedelta(hours=6), run) and run.calls == 2
    assert "catch-up do fin-sync disparado" in caplog.text and "27 h" in caplog.text


def test_e12_recent_good_sync_or_quiet_hours_do_not_fire(conn):
    sync_run(conn, TEN_AM - timedelta(hours=25))
    sync_run(conn, TEN_AM - timedelta(hours=1), ok=0)        # falha recente não conta como boa
    run = Runner(conn)
    assert not hb.maybe_catchup(conn, TEN_AM, run)
    assert hb.maybe_catchup(conn, TEN_AM + timedelta(hours=2), run)   # 27 h
    conn.execute("DELETE FROM app_state")
    conn.commit()
    assert not hb.maybe_catchup(conn, ELEVEN_PM, run)                 # silêncio
    assert run.calls == 1


def test_e12_good_sync_of_any_item_counts(conn):
    sync_run(conn, TEN_AM - timedelta(hours=40), item="a")
    sync_run(conn, TEN_AM - timedelta(hours=3), item="b")
    assert not hb.maybe_catchup(conn, TEN_AM, Runner(conn))


def test_e12_only_failed_runs_count_as_stale_but_empty_history_does_not(conn):
    run = Runner(conn)
    assert not hb.maybe_catchup(conn, TEN_AM, run)            # instalação nova: nada a recuperar
    sync_run(conn, TEN_AM - timedelta(hours=1), ok=0)
    assert hb.maybe_catchup(conn, TEN_AM, run) and run.calls == 1


def test_e12_running_sync_is_not_fired_and_does_not_stamp(conn):
    sync_run(conn, TEN_AM - timedelta(hours=30))
    run = Runner(conn)
    assert not hb.maybe_catchup(conn, TEN_AM, run, sync_running=lambda: True)
    assert run.calls == 0 and state(conn, hb.CATCHUP_KEY) is None
    assert hb.maybe_catchup(conn, TEN_AM + timedelta(minutes=5), run)   # o sync acabou sem sucesso


def test_e12_failed_trigger_is_logged_and_still_waits_6h(conn, caplog):
    sync_run(conn, TEN_AM - timedelta(hours=30))
    run = Runner(conn, error=OSError("C:\\caminho\\secreto"))
    assert hb.maybe_catchup(conn, TEN_AM, run)
    assert "OSError" in caplog.text and "secreto" not in caplog.text
    assert not hb.maybe_catchup(conn, TEN_AM + timedelta(hours=1), run) and run.calls == 1


def test_e12_stamp_in_the_future_does_not_block(conn):
    sync_run(conn, TEN_AM - timedelta(hours=30))
    set_state(conn, hb.CATCHUP_KEY, TEN_AM + timedelta(hours=3))
    run = Runner(conn)
    assert hb.maybe_catchup(conn, TEN_AM, run) and run.calls == 1


# --- executores reais, sem rodar nada de verdade ---

def test_schtasks_runner_uses_the_absolute_exe_without_shell(monkeypatch):
    seen = []

    class Done:
        returncode = 0

    def fake_run(args, **kw):
        seen.append((args, kw))
        return Done()
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setattr(hb.subprocess, "run", fake_run)
    assert hb.schtasks_runner()() is True
    args, kw = seen[0]
    assert Path(args[0]) == Path(r"C:\Windows\System32\schtasks.exe")
    assert args[1:] == ["/Run", "/TN", "fin-sync"]
    assert kw["timeout"] == hb.SCHTASKS_TIMEOUT_S and not kw.get("shell") and kw["check"] is False


def test_sync_running_reads_the_sync_lock(tmp_path):
    db = tmp_path / "fin.db"
    assert not hb.sync_running(db)                             # sem arquivo
    lock = InstanceLock(tmp_path / "sync.lock")
    lock.acquire()
    try:
        assert hb.sync_running(db)                             # fin sync vivo
    finally:
        lock.release()
    assert not hb.sync_running(db)                             # trava solta = arquivo vazio
    (tmp_path / "sync.lock").write_text("424242\n", encoding="ascii")   # sync morto à força
    assert not hb.sync_running(db)
    assert (tmp_path / "sync.lock").read_text(encoding="ascii") == ""


def test_t5fix1_schtasks_failure_logs_warning_with_the_code_only(monkeypatch, caplog):
    class Failed:
        returncode = 1
        stdout = b"ERRO: segredo-do-stdout"
        stderr = b"ERRO: segredo-do-stderr"
    monkeypatch.setattr(hb.subprocess, "run", lambda args, **kw: Failed())
    with caplog.at_level(logging.INFO, logger="fin.ops.heartbeat"):
        assert hb.schtasks_runner()() is False
    [rec] = caplog.records
    assert rec.levelno == logging.WARNING and "código 1" in rec.getMessage()
    assert "segredo" not in caplog.text


def test_t5fix1_failed_trigger_is_a_warning_not_info(conn, caplog):
    sync_run(conn, TEN_AM - timedelta(hours=30))
    with caplog.at_level(logging.INFO, logger="fin.ops.heartbeat"):
        assert hb.maybe_catchup(conn, TEN_AM, Runner(conn, result=False))
    [rec] = caplog.records
    assert rec.levelno == logging.WARNING and "não disparou" in rec.getMessage()
    assert "30 h" in rec.getMessage()
