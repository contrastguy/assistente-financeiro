"""E9.0 T7: caminhos de erro do backup diário que a suíte ainda não exercitava. Tudo em tmp_path;
icacls nunca roda de verdade (o `_run` é falso, menos no teste do próprio `_run`)."""
import errno
import json
import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from fin.ops import backup
from fin.ops.backup import MARKER, check_stale, daily_backup, describe

TODAY = date(2026, 12, 17)
NOW = datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def no_icacls(monkeypatch):
    monkeypatch.setattr(backup, "_run", lambda cmd: subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(backup, "STATE_RETRY_S", 0)


def _state(conn, key):
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _run(conn, tmp_path, **kw):
    return daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=NOW, **kw)


# ---------------------------------------------------------------- funções pequenas

def test_parse_garbage_and_naive_times():
    assert backup._parse("lixo") is None
    assert backup._parse("2026-12-17T10:00:00").tzinfo == timezone.utc


def test_exc_reason_never_has_the_path():
    assert backup._exc_reason(OSError()) == "OSError"
    assert backup._exc_reason(OSError(5, "Erro de E/S", "C:/x/y")) == "OSError: Erro de E/S"
    assert backup._exc_reason(ValueError("ruim")) == "ValueError: ruim"


def test_is_full():
    assert backup._is_full(OSError(errno.ENOSPC, "sem espaço"))
    assert backup._is_full(sqlite3.OperationalError("database or disk is full"))
    assert not backup._is_full(OSError(errno.EIO, "E/S"))


def test_checkpoint_locked_beyond_the_timeout_counts_as_busy():
    class Locked:
        def execute(self, sql):
            raise sqlite3.OperationalError("database is locked")
    assert backup._checkpoint(Locked()) is True


def test_run_executes_a_harmless_command(monkeypatch):
    monkeypatch.undo()   # o `_run` de verdade, com um comando inofensivo
    out = backup._run([sys.executable, "-c", "print('ok')"])
    assert out.returncode == 0 and out.stdout.strip() == "ok"


def test_acl_is_not_touched_outside_windows(tmp_path, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(backup.os, "name", "posix")
        notes = backup._restrict_acl(tmp_path)
    assert notes == []


def test_save_gives_up_after_two_tries_even_if_rollback_fails():
    class Conn:
        def commit(self):
            raise AssertionError("não chega aqui")

        def rollback(self):
            raise sqlite3.OperationalError("no transaction")
    tries = []

    def write(c):
        tries.append(1)
        raise sqlite3.OperationalError("database is locked")
    assert backup._save(Conn(), "x", write) is False and len(tries) == 2


# ---------------------------------------------------------------- daily_backup: falhas

def test_database_that_does_not_open_is_reported_without_state(tmp_path, monkeypatch):
    def broken(path):
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr(backup, "connect", broken)
    r = daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=NOW)
    assert r.status == "falhou" and not r.state_saved
    assert r.error == "o banco não abriu (OperationalError: unable to open database file)"


def test_marker_that_cannot_be_written_fails_the_backup(conn, tmp_path, monkeypatch):
    real = Path.write_text

    def deny(self, *a, **kw):
        if self.name == MARKER:
            raise OSError(5, "Erro de E/S", str(self))
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, "write_text", deny)
    r = _run(conn, tmp_path)
    assert r.status == "falhou" and r.error.endswith("indisponível (OSError: Erro de E/S)")
    assert str(tmp_path) not in r.error


def test_new_disk_that_the_database_cannot_record_fails(conn, tmp_path, monkeypatch):
    real = backup._save
    monkeypatch.setattr(backup, "_save", lambda c, what, write: False if what == "backup_volume_id"
                        else real(c, what, write))
    r = _run(conn, tmp_path, new_volume=True)
    assert r.status == "falhou" and "o banco não gravou o disco novo" in r.error
    assert not (tmp_path / "bk" / backup.backup_name(TODAY)).exists()


def test_free_space_that_cannot_be_read_fails(conn, tmp_path, monkeypatch):
    def broken(path):
        raise OSError(errno.EIO, "dispositivo não está pronto")
    monkeypatch.setattr(backup, "_free_bytes", broken)
    r = _run(conn, tmp_path)
    assert r.status == "falhou" and r.error.endswith("indisponível (OSError: dispositivo não está pronto)")


def test_disk_full_during_the_copy_is_reported_as_full(conn, tmp_path, monkeypatch):
    def full(c):
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(backup, "_quick_check", full)
    r = _run(conn, tmp_path)
    assert r.status == "falhou" and r.error.endswith("cheio")
    assert sorted(p.name for p in (tmp_path / "bk").iterdir()) == [MARKER]


def test_other_copy_error_keeps_its_type(conn, tmp_path, monkeypatch):
    def broken(c):
        raise sqlite3.DatabaseError("file is not a database")
    monkeypatch.setattr(backup, "_quick_check", broken)
    r = _run(conn, tmp_path)
    assert r.status == "falhou" and r.error == "erro ao copiar (DatabaseError: file is not a database)"


def test_temporary_file_that_cannot_be_removed_does_not_fail_the_backup(conn, tmp_path, monkeypatch):
    real = Path.unlink

    def deny(self, *a, **kw):
        if self.name.endswith(".tmp"):
            raise OSError(13, "em uso")
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, "unlink", deny)
    r = _run(conn, tmp_path)
    assert r.status == "ok" and r.path.is_file()


def test_bad_file_of_the_day_that_cannot_be_moved_fails(conn, tmp_path, monkeypatch):
    assert _run(conn, tmp_path).status == "ok"
    final = tmp_path / "bk" / backup.backup_name(TODAY)
    final.write_bytes(b"")
    real = os.replace

    def deny(src, dst):
        if str(dst).endswith(".bad"):
            raise OSError(13, "em uso")
        return real(src, dst)
    monkeypatch.setattr(backup.os, "replace", deny)
    r = daily_backup(tmp_path / "fin.db", tmp_path / "bk", TODAY, now_utc=NOW + timedelta(hours=1))
    assert r.status == "falhou"
    assert r.error == "o backup de hoje está inválido (arquivo vazio) e não deu para separá-lo (PermissionError: em uso)"


# ---------------------------------------------------------------- vigia e status

def test_check_stale_on_an_empty_database_does_nothing(conn):
    assert check_stale(conn, NOW) is False
    assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0


@pytest.mark.parametrize("raw,error", [
    ("texto solto", {"reason": "texto solto"}),
    ("[1, 2]", {"reason": "[1, 2]"}),
    (json.dumps({"reason": "disco cheio", "day": "2026-12-16"}), {"reason": "disco cheio", "day": "2026-12-16"}),
])
def test_backup_status_accepts_any_stored_error(conn, raw, error):
    conn.execute("INSERT INTO app_state(key, value) VALUES ('backup_error', ?)", (raw,))
    conn.commit()
    assert backup.backup_status(conn, NOW)["error"] == error


def test_describe_error_without_day_uses_the_time_or_the_raw_text(conn):
    conn.execute("INSERT INTO app_state(key, value) VALUES ('backup_error', ?)",
                 (json.dumps({"reason": "disco cheio", "at": "quando?"}),))
    conn.commit()
    assert "O backup de quando? falhou: disco cheio" in describe(conn, NOW)
    conn.execute("UPDATE app_state SET value = ? WHERE key = 'backup_error'",
                 (json.dumps({"reason": "disco cheio", "at": "2026-12-16T13:00:00+00:00"}),))
    conn.commit()
    assert "O backup de 16/12/2026 10:00 falhou: disco cheio" in describe(conn, NOW)


def test_prune_ignores_a_folder_named_like_a_bad_file(tmp_path):
    (tmp_path / "fin-2026-12-01.db.20261201T100000.bad").mkdir()
    r = backup.prune(tmp_path, TODAY)
    assert r.removed == [] and r.failures == 0
    assert (tmp_path / "fin-2026-12-01.db.20261201T100000.bad").is_dir()
