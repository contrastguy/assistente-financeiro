"""E9.0 T3: backup diário pela API do SQLite, retenção e falha de disco (só pastas temporárias)."""
import json
import os
import sqlite3
import string
import subprocess
import time
from datetime import date, datetime, timedelta, timezone

import pytest
from typer.testing import CliRunner

from fin import cli
from fin.cli import app
from fin.db import connect, migrate
from fin.ops import backup
from fin.ops.backup import MARKER, PruneResult, check_stale, daily_backup, describe, prune

TODAY = date(2026, 12, 17)  # quinta-feira
NOW = datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc)
STARTED = "2026-12-17T10:59:00+00:00"


@pytest.fixture(autouse=True)
def acl_calls(monkeypatch):
    """icacls nunca roda de verdade nos testes: registra o comando e devolve sucesso."""
    calls = []

    def fake(cmd):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(backup, "_run", fake)
    monkeypatch.setattr(backup, "STATE_RETRY_S", 0)
    return calls


def _names(dest):
    return sorted(p.name for p in dest.iterdir())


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
    assert _names(dest) == [MARKER, "fin-2026-12-17.db"]  # sem -wal/-shm/tmp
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
    assert first.path.stat().st_mtime_ns == mtime and _names(dest) == [MARKER, "fin-2026-12-17.db"]
    assert _state(conn, "last_backup_at") == "2026-12-17T11:00:00+00:00"


def test_copy_that_fails_quick_check_is_discarded(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "_quick_check", lambda c: "*** in database main ***")
    dest = tmp_path / "bk"
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW)
    assert r.status == "falhou" and "quick_check" in r.error
    assert _names(dest) == [MARKER]  # nem o final nem o temporário
    assert _state(conn, "last_backup_at") is None
    assert json.loads(_state(conn, "backup_error"))["reason"] == r.error


@pytest.mark.parametrize("before, copied, ok", [
    ("2026-12-17T10:59:00+00:00", "2026-12-17T10:00:00+00:00", False),  # cópia mais velha
    ("2026-12-17T10:59:00+00:00", None, False),
    ("2026-12-17T10:59:00+00:00", "2026-12-17T10:59:00+00:00", True),
    ("2026-12-17T10:59:00+00:00", "2026-12-17T11:00:00+00:00", True),  # sync no meio da cópia
    (None, None, True),  # banco sem sync ainda
])
def test_copy_check_reads_the_last_sync_before_copying_and_accepts_newer(conn, tmp_path, monkeypatch,
                                                                       before, copied, ok):
    answers = iter([before, copied])  # 1º o banco (antes do src.backup), depois a cópia
    monkeypatch.setattr(backup, "_last_sync", lambda c: next(answers))
    dest = tmp_path / "bk"
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW)
    if ok:
        assert r.status == "ok" and _names(dest) == [MARKER, "fin-2026-12-17.db"]
    else:
        assert r.status == "falhou" and "último sync mais antigo" in r.error
        assert _names(dest) == [MARKER]


# ---------------------------------------------------------------- disco ausente ou cheio (E5)

def test_e5_destination_that_cannot_be_created_records_error_and_warns_once_a_week(conn, tmp_path):
    blocker = tmp_path / "arquivo"
    blocker.write_text("não é pasta", encoding="utf-8")
    dest = blocker / "Backups" / "fin"
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW)
    assert r.status == "falhou" and r.warned and "indisponível" in r.error
    assert "Temp" not in r.error and "Backups" not in r.error  # sem caminho para o usuário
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
    assert r.status == "falhou" and r.error.endswith("cheio") and _names(dest) == [MARKER]


def test_success_after_failure_clears_the_error_and_status_shows_both(conn, tmp_path, monkeypatch):
    real = backup._free_bytes
    monkeypatch.setattr(backup, "_free_bytes", lambda p: 0)
    daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=NOW)
    lines = describe(conn, NOW)
    assert lines[0] == "Último backup: nenhum ainda" and lines[1].startswith("O backup de 17/12/2026 falhou")
    assert _state(conn, "backup_error_warned_at")
    monkeypatch.setattr(backup, "_free_bytes", real)
    later = NOW + timedelta(hours=1)
    r = daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=later)
    assert r.status == "ok" and _state(conn, "backup_error") is None
    assert _state(conn, "backup_error_warned_at") is None  # item 8: a próxima falha avisa na hora
    assert describe(conn, later) == ["Último backup: 17/12/2026 09:00"]  # horário de Brasília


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

    out = prune(dest, TODAY)
    kept = {d for d in days[:7]} | set(sundays[:4])
    assert len(out.removed) == 9 and out.failures == 0  # o .tmp é recente: fica
    left = sorted(p.name for p in dest.iterdir())
    assert left == sorted([f"fin-{d.isoformat()}.db" for d in kept] + foreign + ["fin-2026-10-02.db"])


def test_week_without_sunday_keeps_its_last_backup(tmp_path):
    dest = tmp_path / "bk"
    dest.mkdir()
    recent = [TODAY - timedelta(days=i) for i in range(7)]
    older = [date(2026, 12, 3), date(2026, 12, 5)]  # quinta e sábado, sem domingo na semana
    for d in recent + older:
        _touch(dest, f"fin-{d.isoformat()}.db")
    assert prune(dest, TODAY) == PruneResult(["fin-2026-12-03.db"], 0)


def test_prune_on_missing_folder_does_nothing(tmp_path):
    assert prune(tmp_path / "nao-existe", TODAY) == PruneResult([], 1)  # conta como falha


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


# ---------------------------------------------------------------- corretivo T3 (fix1)

def _first_backup(conn, tmp_path, dest=None):
    _add_run(conn)
    dest = dest or tmp_path / "bk"
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW)
    assert r.status == "ok"
    return dest


@pytest.mark.parametrize("damage", ["vazio", "cabecalho", "truncado"])
def test_existing_file_of_the_day_that_fails_validation_goes_to_bad_and_is_redone(
        conn, tmp_path, damage):
    dest = _first_backup(conn, tmp_path)
    final = dest / "fin-2026-12-17.db"
    good = final.read_bytes()
    final.write_bytes({"vazio": b"", "cabecalho": b"x" * 8192, "truncado": good[:4096]}[damage])
    conn.execute("INSERT INTO app_state(key, value) VALUES ('backup_error', '{\"reason\": \"x\"}')")
    conn.commit()
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW + timedelta(hours=4))
    assert r.status == "ok" and any("separado como .bad" in n for n in r.notes)
    bad = [n for n in _names(dest) if n.endswith(".bad")]
    assert len(bad) == 1 and bad[0].startswith("fin-2026-12-17.db.")
    assert _open_copy(final) == (["ok"], "delete", STARTED)
    assert _state(conn, "backup_error") is None
    assert prune(dest, TODAY).removed == []  # .bad fica fora da retenção


def test_good_file_of_the_day_is_kept_and_clears_an_old_error(conn, tmp_path):
    dest = _first_backup(conn, tmp_path)
    conn.execute("INSERT INTO app_state(key, value) VALUES ('backup_error', '{\"reason\": \"x\"}')")
    conn.commit()
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW + timedelta(hours=4))
    assert r.status == "ja_feito" and r.notes == [] and _state(conn, "backup_error") is None


def test_marker_is_written_on_the_first_copy_and_saved_in_app_state(conn, tmp_path):
    dest = _first_backup(conn, tmp_path)
    guid = (dest / MARKER).read_text(encoding="ascii")
    assert len(guid) == 36 and _state(conn, "backup_volume_id") == guid


def test_swapped_volume_with_missing_folder_fails_without_creating_anything(conn, tmp_path):
    dest = _first_backup(conn, tmp_path)
    for p in dest.iterdir():
        p.unlink()
    dest.rmdir()
    r = daily_backup(tmp_path / "fin.db", dest, TODAY + timedelta(days=1), now_utc=NOW + timedelta(days=1))
    assert r.status == "falhou" and r.error.startswith(f"disco {dest.drive} não é o do backup")
    assert not dest.exists() and r.warned
    assert "não é o do backup" in _outbox(conn)[0][0]


def test_swapped_volume_with_other_marker_fails_without_copying(conn, tmp_path):
    dest = _first_backup(conn, tmp_path)
    (dest / MARKER).write_text("00000000-0000-4000-8000-000000000000", encoding="ascii")
    r = daily_backup(tmp_path / "fin.db", dest, TODAY + timedelta(days=1), now_utc=NOW + timedelta(days=1))
    assert r.status == "falhou" and "não é o do backup" in r.error
    assert "fin-2026-12-18.db" not in _names(dest)
    (dest / MARKER).unlink()  # marcador sumido também reprova
    r = daily_backup(tmp_path / "fin.db", dest, TODAY + timedelta(days=2), now_utc=NOW + timedelta(days=2))
    assert r.status == "falhou" and "não é o do backup" in r.error


def test_new_volume_flag_accepts_a_new_disk_with_a_new_marker(conn, tmp_path):
    old = _first_backup(conn, tmp_path)
    guid = _state(conn, "backup_volume_id")
    new = tmp_path / "outro"
    r = daily_backup(tmp_path / "fin.db", new, TODAY + timedelta(days=1),
                     now_utc=NOW + timedelta(days=1), new_volume=True)
    assert r.status == "ok" and (new / MARKER).read_text(encoding="ascii") != guid
    assert _state(conn, "backup_volume_id") == (new / MARKER).read_text(encoding="ascii")
    assert (old / MARKER).read_text(encoding="ascii") == guid  # o disco antigo não é tocado


def test_backup_from_before_the_marker_adopts_the_existing_folder(conn, tmp_path):
    dest = tmp_path / "bk"
    dest.mkdir()
    conn.execute("INSERT INTO app_state(key, value) VALUES ('last_backup_at', '2026-12-16T11:00:00+00:00')")
    _add_run(conn)
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW)
    assert r.status == "ok" and _state(conn, "backup_volume_id") == (dest / MARKER).read_text(encoding="ascii")


@pytest.mark.skipif(os.name != "nt", reason="icacls só no Windows")
def test_acl_is_restricted_only_when_the_code_creates_the_folder(conn, tmp_path, acl_calls):
    dest = _first_backup(conn, tmp_path)
    [cmd] = acl_calls
    assert cmd[:4] == ["icacls", str(dest), "/inheritance:r", "/grant:r"]
    assert cmd[4].endswith(":(OI)(CI)F") and "*S-1-5-18:(OI)(CI)F" in cmd
    assert "*S-1-5-32-544:(OI)(CI)F" in cmd  # Administradores pelo SID, sem depender do idioma
    existing = tmp_path / "existente"
    existing.mkdir()
    daily_backup(tmp_path / "fin.db", existing, TODAY, now_utc=NOW, new_volume=True)
    assert len(acl_calls) == 1  # pasta que já existia: nunca mexe na ACL


@pytest.mark.skipif(os.name != "nt", reason="icacls só no Windows")
@pytest.mark.parametrize("outcome", ["codigo", "excecao"])
def test_acl_failure_is_a_note_not_a_backup_error(conn, tmp_path, monkeypatch, outcome):
    def fake(cmd):
        if outcome == "excecao":
            raise FileNotFoundError(2, "icacls não encontrado")
        return subprocess.CompletedProcess(cmd, 5, "", "Acesso negado.")

    monkeypatch.setattr(backup, "_run", fake)
    dest = _first_backup(conn, tmp_path)
    r_note = _state(conn, "backup_note")
    assert r_note and r_note.startswith("acesso à pasta de backup não restringido")
    assert _state(conn, "backup_error") is None and (dest / "fin-2026-12-17.db").is_file()
    assert describe(conn, NOW)[-1] == f"Nota do backup: {r_note}"


def test_prune_removes_temporary_files_older_than_one_day(tmp_path):
    dest = tmp_path / "bk"
    dest.mkdir()
    old, fresh = dest / ".fin-2026-12-10.db.999.tmp", dest / ".fin-2026-12-17.db.123.tmp"
    for p in (old, fresh, dest / ".outro.tmp"):
        p.write_bytes(b"x")
    two_days_ago = time.time() - 2 * 24 * 3600
    os.utime(old, (two_days_ago, two_days_ago))
    os.utime(dest / ".outro.tmp", (two_days_ago, two_days_ago))
    assert prune(dest, TODAY) == PruneResult([old.name], 0)
    assert _names(dest) == [".fin-2026-12-17.db.123.tmp", ".outro.tmp"]


def test_prune_counts_failures_and_daily_backup_shows_a_note(conn, tmp_path, monkeypatch):
    dest = tmp_path / "bk"
    dest.mkdir()
    for i in range(1, 12):
        _touch(dest, f"fin-2026-12-{i:02d}.db")
    real = type(dest).unlink

    def deny(self, *a, **kw):
        if self.name.startswith("fin-"):
            raise PermissionError(13, "Permission denied")
        return real(self, *a, **kw)

    monkeypatch.setattr(type(dest), "unlink", deny)
    out = prune(dest, TODAY)
    assert out.removed == [] and out.failures > 0
    monkeypatch.setattr(type(dest), "unlink", real)

    monkeypatch.setattr(backup, "prune", lambda *a, **k: PruneResult(["x"], 2))
    _add_run(conn)
    r = daily_backup(tmp_path / "fin.db", tmp_path / "novo", TODAY, now_utc=NOW)
    assert r.status == "ok" and r.prune_failures == 2
    note = "a retenção não conseguiu ler ou apagar 2 arquivo(s) na pasta de backup"
    assert _state(conn, "backup_note") == note and f"Nota do backup: {note}" in describe(conn, NOW)
    monkeypatch.setattr(backup, "prune", lambda *a, **k: PruneResult([], 0))
    daily_backup(tmp_path / "fin.db", tmp_path / "novo", TODAY + timedelta(days=1),
                 now_utc=NOW + timedelta(days=1))
    assert _state(conn, "backup_note") is None  # some quando a retenção volta a funcionar


def test_state_write_is_retried_once_and_never_raises(conn, tmp_path, monkeypatch):
    calls = []

    def locked(*a, **kw):
        calls.append(1)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(backup, "_mark_done", locked)
    _add_run(conn)
    r = daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=NOW)
    assert r.status == "ok" and not r.state_saved and len(calls) == 2
    assert r.path.is_file()  # o arquivo não depende do app_state

    monkeypatch.setattr(backup, "_record_failure", locked)
    r = daily_backup(tmp_path / "fin.db", "relativo/bk", TODAY, now_utc=NOW)
    assert r.status == "falhou" and not r.state_saved and len(calls) == 4

    once = iter([sqlite3.OperationalError("database is locked")])
    real = backup._set

    def flaky(c, k, v):
        err = next(once, None)
        if err:
            raise err
        real(c, k, v)

    monkeypatch.undo()
    monkeypatch.setattr(backup, "STATE_RETRY_S", 0)
    monkeypatch.setattr(backup, "_run", lambda cmd: subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(backup, "_set", flaky)
    r = daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY + timedelta(days=1),
                     now_utc=NOW + timedelta(days=1))
    assert r.status == "ok" and r.state_saved and _state(conn, "last_backup_at")


def test_relative_destination_is_rejected(conn, tmp_path):
    r = daily_backup(tmp_path / "fin.db", "relativo/bk", TODAY, now_utc=NOW)
    assert r.status == "falhou" and "absoluto" in r.error
    assert not (tmp_path / "relativo").exists()


def test_user_reason_is_short_and_has_no_path(conn, tmp_path, monkeypatch):
    long_path = tmp_path / ("x" * 300)
    monkeypatch.setattr(backup, "_copy", lambda *a: (_ for _ in ()).throw(
        OSError(5, "Erro de E/S " + "y" * 400, str(long_path))))
    r = daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=NOW)
    assert r.status == "falhou" and r.error.startswith("OSError: Erro de E/S")
    assert len(r.error) <= backup.REASON_MAX and r.error.endswith("…")
    assert "xxxx" not in r.error and "xxxx" not in _outbox(conn)[0][0]


# ---------------------------------------------------------------- backup parado

def _set_state(conn, key, value):
    conn.execute("INSERT INTO app_state(key, value) VALUES (?, ?)", (key, value))
    conn.commit()


def test_describe_flags_a_stale_backup_and_an_empty_bank_is_not_alarmed(conn):
    assert describe(conn, NOW) == ["Último backup: nenhum ainda"]  # banco vazio: sem alarme
    _add_run(conn)
    assert describe(conn, NOW)[1] == "Backup parado: nenhum backup feito ainda"
    _set_state(conn, "last_backup_at", "2026-12-15T10:00:00+00:00")
    assert describe(conn, NOW)[1] == "Backup parado: o último é de 15/12/2026 07:00, há mais de 48 h"
    assert describe(conn, datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc)) == [
        "Último backup: 15/12/2026 07:00"]  # 47 h: ainda em dia


def test_check_stale_warns_at_most_once_a_week(conn):
    _set_state(conn, "last_backup_at", "2026-12-14T10:00:00+00:00")
    seen = []
    for hours in (0, 24, 24 * 6, 24 * 7, 24 * 8):
        seen.append(check_stale(conn, NOW + timedelta(hours=hours)))
    assert seen == [True, False, False, True, False]
    [(text, urgency, source, fmt, expires), _] = _outbox(conn)
    assert text.startswith("⚠️ O backup do banco está parado: o último é de 14/12/2026 07:00")
    assert (urgency, source, fmt, expires) == ("immediate", "sistema", "text", None)


def test_check_stale_without_any_backup_waits_48h_from_the_first_look(conn):
    _add_run(conn)
    assert not check_stale(conn, NOW)  # anota quando viu; o 1º backup roda logo depois do vigia
    assert not check_stale(conn, NOW + timedelta(hours=47))
    assert check_stale(conn, NOW + timedelta(hours=49))
    assert "nenhum backup feito ainda" in _outbox(conn)[0][0]


def test_check_stale_is_quiet_if_the_failure_warning_went_out_this_week(conn):
    _set_state(conn, "last_backup_at", "2026-12-14T10:00:00+00:00")
    _set_state(conn, "backup_error_warned_at", "2026-12-16T11:00:00+00:00")
    assert not check_stale(conn, NOW) and _outbox(conn) == []


def test_cli_vigia_enqueues_the_stale_backup_warning(cli_db, monkeypatch):
    monkeypatch.setattr(cli, "_now_utc", lambda: NOW)
    conn = connect(cli_db)
    _set_state(conn, "last_backup_at", "2026-12-14T10:00:00+00:00")
    conn.close()
    r = CliRunner().invoke(app, ["vigia"])
    assert r.exit_code == 0, r.output
    assert "AVISO backup parado há mais de 48 h: aviso enfileirado." in r.stdout
    r = CliRunner().invoke(app, ["vigia", "--json"])
    assert r.exit_code == 0 and "AVISO" not in r.stdout  # JSON do vigia sem mudança
    conn = connect(cli_db)
    try:
        assert [t for (t, *_) in _outbox(conn) if "parado" in t] and _state(conn, "backup_stale_warned_at")
    finally:
        conn.close()


def test_cli_status_shows_stale_backup_and_json_has_backup_state(cli_db, monkeypatch):
    from tests.factories import add_item
    monkeypatch.setattr(cli, "_now_utc", lambda: NOW)
    conn = connect(cli_db)
    add_item(conn, "it1", level="OK", message="ok")
    _set_state(conn, "last_backup_at", "2026-12-14T10:00:00+00:00")
    conn.close()
    r = CliRunner().invoke(app, ["status"])
    assert "AVISO Backup parado: o último é de 14/12/2026 07:00" in r.stdout
    r = CliRunner().invoke(app, ["status", "--json"])
    [row] = json.loads(r.stdout)
    assert row["item_id"] == "it1" and row["backup"]["last_backup_at"] == "2026-12-14T10:00:00+00:00"
    assert row["backup"]["stale"].startswith("o último é de") and row["backup"]["error"] is None


def test_cli_rejects_relative_destination_and_relative_env(cli_db, tmp_path, monkeypatch):
    r = CliRunner().invoke(app, ["backup", "--diario", "--destino", "relativo\\bk"])
    assert r.exit_code == 1 and "absoluto" in r.output and not (tmp_path / "relativo").exists()
    monkeypatch.setenv("FIN_BACKUP_DIR", "relativo\\bk")
    r = CliRunner().invoke(app, ["backup", "--diario"])
    assert r.exit_code == 1 and "FIN_BACKUP_DIR" in r.output and "absoluto" in r.output


def test_cli_novo_disco(cli_db, tmp_path):
    runner = CliRunner()
    assert runner.invoke(app, ["backup", "--diario", "--destino", str(tmp_path / "a")]).exit_code == 0
    r = runner.invoke(app, ["backup", "--diario", "--destino", str(tmp_path / "b")])
    assert "não é o do backup" in r.stdout and "--novo-disco" in r.stdout
    r = runner.invoke(app, ["backup", "--diario", "--novo-disco", "--destino", str(tmp_path / "b")])
    assert r.exit_code == 0 and "Backup de hoje gravado" in r.stdout
    assert runner.invoke(app, ["backup", "--novo-disco"]).exit_code == 1


# ---------------------------------------------------------------- corretivo T3 (fix2)

def test_b1_prune_keeps_at_most_3_bad_files_none_older_than_30_days(tmp_path, monkeypatch):
    dest = tmp_path / "bk"
    dest.mkdir()
    now = NOW.timestamp()
    stamps = [NOW - timedelta(days=d) for d in (1, 2, 31, 3, 40)]
    names = [f"fin-2026-12-{i + 1:02d}.db.{s:%Y%m%dT%H%M%S}.bad" for i, s in enumerate(stamps)]
    for n in names + ["outro.bad", "fin-2026-12-01.db.20261399T000000.bad"]:
        _touch(dest, n)
    out = prune(dest, TODAY, now)
    # ficam os 3 mais novos (1, 2 e 3 dias); 31 e 40 dias saem (4º e 5º, e velhos)
    assert out == PruneResult(sorted([names[2], names[4]]), 0)
    assert _names(dest) == sorted([names[0], names[1], names[3], "outro.bad",
                                   "fin-2026-12-01.db.20261399T000000.bad"])
    real = type(dest).unlink
    monkeypatch.setattr(type(dest), "unlink", lambda self, *a, **k: (_ for _ in ()).throw(
        PermissionError(13, "Permission denied")))
    for d in (4, 5):
        _touch(dest, f"fin-2026-12-0{d}.db.{NOW - timedelta(days=d):%Y%m%dT%H%M%S}.bad")
    assert prune(dest, TODAY, now).failures == 2  # 5 .bad: os 2 excedentes não saem e contam
    monkeypatch.setattr(type(dest), "unlink", real)


def test_b1_bad_older_than_30_days_goes_even_below_the_cap(tmp_path):
    dest = tmp_path / "bk"
    dest.mkdir()
    young, old = (f"fin-2026-12-0{i}.db.{NOW - timedelta(days=d):%Y%m%dT%H%M%S}.bad"
                  for i, d in ((1, 29), (2, 31)))
    _touch(dest, young)
    _touch(dest, old)
    assert prune(dest, TODAY, NOW.timestamp()) == PruneResult([old], 0)
    assert prune(dest, TODAY, NOW.timestamp(), only_tmp=True) == PruneResult([], 0)


def test_b1_quarantined_files_are_capped_by_the_daily_backup(conn, tmp_path):
    dest = _first_backup(conn, tmp_path)
    final = dest / "fin-2026-12-17.db"
    for h in range(1, 6):
        final.write_bytes(b"")
        r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW + timedelta(hours=h))
        assert r.status == "ok"
    assert len([n for n in _names(dest) if n.endswith(".bad")]) == 3


def test_b2_note_survives_ja_feito_and_failure_and_clears_on_a_clean_new_copy(conn, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "_restrict_acl", lambda p: ["acesso à pasta de backup não restringido (x)"])
    dest = _first_backup(conn, tmp_path)
    note = _state(conn, "backup_note")
    assert note.startswith("acesso à pasta")
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW + timedelta(hours=4))
    assert r.status == "ja_feito" and _state(conn, "backup_note") == note
    real = backup._free_bytes
    monkeypatch.setattr(backup, "_free_bytes", lambda p: 0)
    r = daily_backup(tmp_path / "fin.db", dest, TODAY + timedelta(days=1), now_utc=NOW + timedelta(days=1))
    assert r.status == "falhou" and _state(conn, "backup_note") == note
    monkeypatch.setattr(backup, "_free_bytes", real)
    r = daily_backup(tmp_path / "fin.db", dest, TODAY + timedelta(days=1),
                     now_utc=NOW + timedelta(days=1, hours=1))
    assert r.status == "ok" and r.notes == [] and _state(conn, "backup_note") is None


def test_b3_new_volume_is_saved_before_the_copy_so_a_failed_copy_does_not_block_later_runs(
        conn, tmp_path, monkeypatch):
    _first_backup(conn, tmp_path)
    new = tmp_path / "outro"
    real = backup._free_bytes
    monkeypatch.setattr(backup, "_free_bytes", lambda p: 0)
    r = daily_backup(tmp_path / "fin.db", new, TODAY + timedelta(days=1),
                     now_utc=NOW + timedelta(days=1), new_volume=True)
    assert r.status == "falhou" and r.error.endswith("cheio")
    assert _state(conn, "backup_volume_id") == (new / MARKER).read_text(encoding="ascii")
    monkeypatch.setattr(backup, "_free_bytes", real)
    r = daily_backup(tmp_path / "fin.db", new, TODAY + timedelta(days=2), now_utc=NOW + timedelta(days=2))
    assert r.status == "ok"  # o agendado (sem --novo-disco) segue no disco novo


def test_b4_failed_backup_still_removes_old_tmp_files_only(conn, tmp_path, monkeypatch):
    dest = _first_backup(conn, tmp_path)
    old_tmp = dest / ".fin-2026-12-10.db.999.tmp"
    old_tmp.write_bytes(b"x")
    two_days_ago = NOW.timestamp() - 2 * 24 * 3600
    os.utime(old_tmp, (two_days_ago, two_days_ago))
    for i in range(1, 12):
        _touch(dest, f"fin-2026-11-{i:02d}.db")  # retenção normal teria o que apagar
    monkeypatch.setattr(backup, "_free_bytes", lambda p: 0)
    r = daily_backup(tmp_path / "fin.db", dest, TODAY + timedelta(days=1), now_utc=NOW + timedelta(days=1))
    assert r.status == "falhou" and r.pruned == [old_tmp.name]
    assert not old_tmp.exists() and len([n for n in _names(dest) if n.startswith("fin-2026-11-")]) == 11


def test_b4_unverified_destination_is_not_touched(conn, tmp_path):
    dest = _first_backup(conn, tmp_path)
    (dest / MARKER).write_text("00000000-0000-4000-8000-000000000000", encoding="ascii")
    old_tmp = dest / ".fin-2026-12-10.db.999.tmp"
    old_tmp.write_bytes(b"x")
    os.utime(old_tmp, (0, 0))
    r = daily_backup(tmp_path / "fin.db", dest, TODAY + timedelta(days=1), now_utc=NOW + timedelta(days=1))
    assert r.status == "falhou" and "não é o do backup" in r.error and old_tmp.exists()


def test_b5_cli_failure_without_saved_state_does_not_claim_a_warning(cli_db, tmp_path, monkeypatch):
    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(backup, "_record_failure", locked)
    monkeypatch.setattr(backup, "_free_bytes", lambda p: 0)
    r = CliRunner().invoke(app, ["backup", "--diario", "--destino", str(tmp_path / "bk")])
    assert r.exit_code == 0, r.output
    assert "o estado não foi gravado no banco e nenhum aviso foi enfileirado" in r.stdout
    assert "já avisado" not in r.stdout and "aviso enfileirado;" not in r.stdout


def test_b7_backup_json_exposes_the_state_even_without_connections(cli_db, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_now_utc", lambda: NOW)
    r = CliRunner().invoke(app, ["backup", "--diario", "--destino", str(tmp_path / "bk"), "--json"])
    data = json.loads(r.stdout)
    assert data["backup"]["last_backup_at"] == "2026-12-17T11:00:00+00:00" and data["backup"]["error"] is None
    assert json.loads(CliRunner().invoke(app, ["status", "--json"]).stdout) == []  # contrato mantido


# ---------------------------------------------------------------- corretivo T3 (fix3)

def _deny_is_file(monkeypatch, dest):
    real = type(dest).is_file

    def is_file(self):
        if self.name.startswith("fin-2026-11-"):
            raise PermissionError(13, "Acesso negado")
        return real(self)

    monkeypatch.setattr(type(dest), "is_file", is_file)


def test_fix3_is_file_error_in_prune_is_counted_on_success(conn, tmp_path, monkeypatch):
    dest = _first_backup(conn, tmp_path)
    for i in range(1, 4):
        _touch(dest, f"fin-2026-11-{i:02d}.db")
    _deny_is_file(monkeypatch, dest)
    r = daily_backup(tmp_path / "fin.db", dest, TODAY + timedelta(days=1), now_utc=NOW + timedelta(days=1))
    assert r.status == "ok" and r.prune_failures == 3 and r.state_saved
    assert _state(conn, "last_backup_at") == "2026-12-18T11:00:00+00:00"
    assert "não conseguiu ler ou apagar 3 arquivo(s)" in _state(conn, "backup_note")


def test_fix3_prune_error_on_failure_path_keeps_backup_error(conn, tmp_path, monkeypatch):
    dest = _first_backup(conn, tmp_path)
    monkeypatch.setattr(backup, "_free_bytes", lambda p: 0)
    real = type(dest).is_file

    def is_file(self):
        if self.name.endswith(".tmp"):
            raise PermissionError(13, "Acesso negado")
        return real(self)

    (dest / ".fin-2026-12-10.db.999.tmp").write_bytes(b"x")
    monkeypatch.setattr(type(dest), "is_file", is_file)
    r = daily_backup(tmp_path / "fin.db", dest, TODAY + timedelta(days=1), now_utc=NOW + timedelta(days=1))
    assert r.status == "falhou" and r.error.endswith("cheio") and r.prune_failures == 1
    assert json.loads(_state(conn, "backup_error"))["reason"] == r.error and r.warned


def test_fix3_unexpected_oserror_inside_prune_never_raises(conn, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError(5, "Erro de E/S")

    monkeypatch.setattr(backup, "prune", boom)
    _add_run(conn)
    r = daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=NOW)
    assert r.status == "ok" and r.prune_failures == 1 and _state(conn, "last_backup_at")
    monkeypatch.setattr(backup, "_free_bytes", lambda p: 0)
    r = daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY + timedelta(days=1),
                     now_utc=NOW + timedelta(days=1))
    assert r.status == "falhou" and _state(conn, "backup_error")


def test_fix3_new_volume_over_a_folder_with_another_marker_leaves_a_note(conn, tmp_path):
    dest = tmp_path / "bk"
    dest.mkdir()
    old = "abcdef12-0000-4000-8000-000000000000"
    (dest / MARKER).write_text(old, encoding="ascii")
    _add_run(conn)
    r = daily_backup(tmp_path / "fin.db", dest, TODAY, now_utc=NOW, new_volume=True)
    assert r.status == "ok" and r.notes == ["marcador anterior substituído (abcdef12…)"]
    assert old not in _state(conn, "backup_note") and (dest / MARKER).read_text(encoding="ascii") != old
