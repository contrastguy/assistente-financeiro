"""E9.0 T3: backup diário pela API do SQLite, retenção e falha de disco (só pastas temporárias)."""
import json
import os
import sqlite3
import string
from datetime import date, datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from fin import cli
from fin.cli import app
from fin.db import connect, migrate
from fin.ops import backup
from fin.ops.backup import daily_backup, describe, prune

TODAY = date(2026, 12, 17)  # quinta-feira
NOW = datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc)
STARTED = "2026-12-17T10:59:00+00:00"


def _add_run(conn, started=STARTED):
    conn.execute("INSERT INTO sync_runs(item_id, started_at, finished_at, ok, message)"
                 " VALUES ('it1', ?, ?, 1, 'ok')", (started, started))
    conn.commit()


def _state(conn, key):
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _outbox(conn):
    return conn.execute("SELECT text, urgency, source, format, expires_at FROM outbox").fetchall()


def _open_copy(path):
    copy = sqlite3.connect(path)
    try:
        return ([r[0] for r in copy.execute("PRAGMA quick_check")],
                copy.execute("PRAGMA journal_mode").fetchone()[0],
                copy.execute("SELECT MAX(started_at) FROM sync_runs").fetchone()[0])
    finally:
        copy.close()


# ---------------------------------------------------------------- cópia

def test_e3_row_still_in_the_wal_goes_into_the_backup(conn, tmp_path, monkeypatch):
    conn.execute("PRAGMA wal_autocheckpoint=0")
    _add_run(conn)
    wal = tmp_path / "fin.db-wal"
    assert wal.stat().st_size > 0
    monkeypatch.setattr(backup, "_checkpoint", lambda c: True)  # "ocupado": o WAL fica como está
    dest = tmp_path / "bk"
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW)
    assert (r.status, r.path, r.checkpoint_busy) == ("ok", dest / "fin-2026-12-17.db", True)
    assert wal.stat().st_size > 0  # a linha só estava no WAL: veio pela API, não pelo arquivo
    assert _open_copy(r.path) == (["ok"], "delete", STARTED)
    assert sorted(p.name for p in dest.iterdir()) == ["fin-2026-12-17.db"]  # sem -wal/-shm/tmp
    assert _state(conn, "last_backup_at") == "2026-12-17T11:00:00+00:00"


def test_checkpoint_truncates_the_wal_when_nobody_is_reading(conn, tmp_path, monkeypatch):
    _add_run(conn)
    wal, sizes, real = tmp_path / "fin.db-wal", [], backup._checkpoint

    def spy(c):
        busy = real(c)
        sizes.append(wal.stat().st_size)  # logo depois do checkpoint (app_state ainda não gravado)
        return busy

    monkeypatch.setattr(backup, "_checkpoint", spy)
    r = daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=NOW)
    assert r.status == "ok" and not r.checkpoint_busy and sizes == [0]
    assert _open_copy(r.path)[2] == STARTED


def test_open_reader_makes_the_checkpoint_busy_and_the_backup_still_has_everything(conn, tmp_path):
    reader = connect(tmp_path / "fin.db")
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM sync_runs").fetchone()  # segura um snapshot antigo
        _add_run(conn)
        r = daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=NOW,
                         checkpoint_timeout_ms=0)
    finally:
        reader.close()
    assert r.status == "ok" and r.checkpoint_busy
    assert _open_copy(r.path) == (["ok"], "delete", STARTED)


def test_second_run_on_the_same_day_does_not_copy_again(conn, tmp_path):
    _add_run(conn)
    dest = tmp_path / "bk"
    first = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW)
    mtime = first.path.stat().st_mtime_ns
    _add_run(conn, "2026-12-17T15:00:00+00:00")
    again = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW + timedelta(hours=4))
    assert again.status == "ja_feito" and again.path == first.path
    assert first.path.stat().st_mtime_ns == mtime and len(list(dest.iterdir())) == 1
    assert _state(conn, "last_backup_at") == "2026-12-17T11:00:00+00:00"


def test_copy_that_fails_quick_check_is_discarded(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "_quick_check", lambda c: "*** in database main ***")
    dest = tmp_path / "bk"
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW)
    assert r.status == "falhou" and "quick_check" in r.error
    assert list(dest.iterdir()) == []  # nem o final nem o temporário
    assert _state(conn, "last_backup_at") is None
    assert json.loads(_state(conn, "backup_error"))["reason"] == r.error


def test_copy_that_does_not_match_the_last_sync_is_discarded(conn, tmp_path, monkeypatch):
    answers = iter(["2026-12-17T10:00:00+00:00", "2026-12-17T10:59:00+00:00"])  # cópia, banco
    monkeypatch.setattr(backup, "_last_sync", lambda c: next(answers))
    dest = tmp_path / "bk"
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW)
    assert r.status == "falhou" and "último sync diferente" in r.error
    assert list(dest.iterdir()) == []


# ---------------------------------------------------------------- disco ausente ou cheio (E5)

def test_e5_destination_that_cannot_be_created_records_error_and_warns_once_a_week(conn, tmp_path):
    blocker = tmp_path / "arquivo"
    blocker.write_text("não é pasta", encoding="utf-8")
    dest = blocker / "Backups" / "fin"
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW)
    assert r.status == "falhou" and r.warned and "indisponível" in r.error
    err = json.loads(_state(conn, "backup_error"))
    assert err == {"at": "2026-12-17T11:00:00+00:00", "day": "2026-12-17", "reason": r.error}
    [(text, urgency, source, fmt, expires)] = _outbox(conn)
    assert text.startswith("⚠️ O backup de hoje falhou: ") and r.error in text
    assert (urgency, source, fmt, expires) == ("immediate", "sistema", "text", None)

    for days, warned, total in ((1, False, 1), (6, False, 1), (7, True, 2), (8, False, 2)):
        r = daily_backup(tmp_path / "fin.db", dest, TODAY + timedelta(days=days),
                         now_utc=NOW + timedelta(days=days))
        assert (r.status, r.warned, len(_outbox(conn))) == ("falhou", warned, total), days


def _free_drive() -> str | None:
    if os.name != "nt":
        return None
    return next((f"{c}:" for c in reversed(string.ascii_uppercase[3:])
                 if not os.path.exists(f"{c}:\\")), None)


def test_e5_missing_drive_uses_the_spec_message(conn, tmp_path):
    drive = _free_drive()
    if drive is None:
        pytest.skip("sem letra de unidade livre (ou não é Windows)")
    r = daily_backup(tmp_path / "fin.db", f"{drive}\\Backups\\fin", TODAY, now_utc=NOW)
    assert r.status == "falhou" and r.error == f"disco {drive} indisponível"
    assert f"O backup de hoje falhou: disco {drive} indisponível." in _outbox(conn)[0][0]


def test_full_disk_is_reported_before_copying(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "_free_bytes", lambda p: 0)
    dest = tmp_path / "bk"
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW)
    assert r.status == "falhou" and r.error.endswith("cheio") and list(dest.iterdir()) == []


def test_success_after_failure_clears_the_error_and_status_shows_both(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "_free_bytes", lambda p: 0)
    daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=NOW)
    lines = describe(conn)
    assert lines[0] == "Último backup: nenhum ainda" and lines[1].startswith("O backup de 17/12/2026 falhou")
    monkeypatch.undo()
    r = daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=NOW + timedelta(hours=1))
    assert r.status == "ok" and _state(conn, "backup_error") is None
    assert describe(conn) == ["Último backup: 17/12/2026 09:00"]  # horário de Brasília


def test_status_card_shows_the_last_backup(conn, tmp_path):
    from fin.telegram import cards
    from tests.factories import add_account, add_item
    add_item(conn, "it1", level="OK", message="ok")
    add_account(conn, "Banco Bradesco")
    conn.commit()
    daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=NOW)
    assert "💾 Último backup: 17/12/2026 08:00" in cards.status(conn).text


# ---------------------------------------------------------------- retenção (E4)

def _touch(dest, name):
    (dest / name).write_bytes(b"x")


def test_e4_retention_keeps_7_daily_and_4_sundays_and_ignores_other_files(tmp_path):
    dest = tmp_path / "bk"
    dest.mkdir()
    days = [TODAY - timedelta(days=i) for i in range(10)]  # 08 a 17/12
    sundays = [date(2026, 11, 29), date(2026, 11, 22), date(2026, 11, 15), date(2026, 11, 8),
               date(2026, 11, 1), date(2026, 10, 25)]
    others = [date(2026, 11, 28), date(2026, 11, 17), date(2026, 11, 3), date(2026, 10, 21)]
    assert all(d.isoweekday() == 7 for d in sundays)
    for d in days + sundays + others:  # 20 arquivos falsos
        _touch(dest, f"fin-{d.isoformat()}.db")
    foreign = ["outro.db", "fin-2026-02-30.db", "fin-2026-10-01.db-wal", "fin-2027-01-01.db",
               ".fin-2026-12-17.db.123.tmp", "fin-2026-10-01.db.bak"]
    for name in foreign:
        _touch(dest, name)
    (dest / "fin-2026-10-02.db").mkdir()

    removed = prune(dest, TODAY)
    kept = {d for d in days[:7]} | set(sundays[:4])
    assert len(removed) == 9
    left = sorted(p.name for p in dest.iterdir())
    assert left == sorted([f"fin-{d.isoformat()}.db" for d in kept] + foreign + ["fin-2026-10-02.db"])


def test_week_without_sunday_keeps_its_last_backup(tmp_path):
    dest = tmp_path / "bk"
    dest.mkdir()
    recent = [TODAY - timedelta(days=i) for i in range(7)]
    older = [date(2026, 12, 3), date(2026, 12, 5)]  # quinta e sábado, sem domingo na semana
    for d in recent + older:
        _touch(dest, f"fin-{d.isoformat()}.db")
    assert prune(dest, TODAY) == ["fin-2026-12-03.db"]


def test_prune_on_missing_folder_does_nothing(tmp_path):
    assert prune(tmp_path / "nao-existe", TODAY) == []


# ---------------------------------------------------------------- CLI

@pytest.fixture
def cli_db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # nenhum .env real é lido
    path = tmp_path / "dados" / "fin.db"
    monkeypatch.setenv("FIN_DB_PATH", str(path))
    monkeypatch.delenv("FIN_BACKUP_DIR", raising=False)
    monkeypatch.setattr(cli, "_today", lambda: TODAY)
    c = connect(path)
    migrate(c)
    c.close()
    return path


def test_cli_backup_diario_writes_once_and_status_shows_it(cli_db, tmp_path):
    runner = CliRunner()
    dest = tmp_path / "bk"
    r = runner.invoke(app, ["backup", "--diario", "--destino", str(dest)])
    assert r.exit_code == 0, r.output
    assert "Backup de hoje gravado" in r.stdout and (dest / "fin-2026-12-17.db").is_file()
    r = runner.invoke(app, ["backup", "--diario", "--destino", str(dest), "--json"])
    data = json.loads(r.stdout)
    assert r.exit_code == 0 and data["status"] == "ja_feito" and data["path"].endswith("fin-2026-12-17.db")
    r = runner.invoke(app, ["status"])
    assert r.exit_code == 0 and "Último backup: " in r.stdout and "nenhum" not in r.stdout


def test_cli_backup_missing_destination_exits_0_and_records_the_error(cli_db, tmp_path):
    blocker = tmp_path / "arquivo"
    blocker.write_text("x", encoding="utf-8")
    runner = CliRunner()
    r = runner.invoke(app, ["backup", "--diario", "--destino", str(blocker / "fin")])
    assert r.exit_code == 0, r.output
    assert "AVISO o backup de hoje falhou" in r.stdout and "aviso enfileirado" in r.stdout
    conn = connect(cli_db)
    try:
        assert _state(conn, "backup_error") and len(_outbox(conn)) == 1
    finally:
        conn.close()
    r = runner.invoke(app, ["status"])
    assert "AVISO O backup de 17/12/2026 falhou" in r.stdout


def test_cli_backup_without_flag_only_reads(cli_db, tmp_path):
    r = CliRunner().invoke(app, ["backup", "--destino", str(tmp_path / "bk")])
    assert r.exit_code == 0 and "Último backup: nenhum ainda" in r.stdout
    assert not (tmp_path / "bk").exists()
