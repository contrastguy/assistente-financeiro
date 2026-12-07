"""outbox.urgency: não urgente respeita o silêncio na hora do envio; urgente sai a qualquer hora."""
import sqlite3
from datetime import datetime, timezone

import pytest

from fin import db as fin_db
from fin.db import connect, migrate
from fin.telegram.bot import bot_iteration
from fin.telegram.delivery import build_digest, flush_outbox
from fin.vigia.config import VigiaConfig
from fin.vigia.rules import Candidate
from fin.vigia.runner import VigiaReport, _process_new, run_vigia

DAY = datetime(2026, 12, 4, 13, 0, tzinfo=timezone.utc)      # 10:00 em Brasília
NIGHT = datetime(2026, 12, 5, 2, 30, tzinfo=timezone.utc)    # 23:30 de 04/12
MORNING = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)  # 07:00 de 05/12


class Client:
    def __init__(self):
        self.sent = []

    def get_updates(self, offset, timeout=25):
        return []

    def send_message(self, chat_id, text, buttons=None):
        self.sent.append(text)
        return len(self.sent)


def queue(conn, urgency, text):
    """Alerta enfileirado de dia, como o Vigia faz."""
    c = Candidate(f"k:{text}", "r", f"t:{text}", urgency, text, silenceable=False)
    _process_new(conn, c, DAY, VigiaConfig(), VigiaReport(False, 0, 0, 0, 0))


def urgencies(conn):
    return [r[0] for r in conn.execute("SELECT urgency FROM outbox ORDER BY id")]


def test_overdue_non_urgent_waits_and_urgent_leaves_at_night(conn):
    queue(conn, "immediate", "fatura vence")
    queue(conn, "urgent", "banco com erro")
    c = Client()
    assert flush_outbox(conn, c, 7, NIGHT) == 1
    assert c.sent == ["banco com erro"]
    assert conn.execute("SELECT attempts, sent_at, last_error FROM outbox WHERE urgency = 'immediate'"
                        ).fetchone()[:] == (0, None, None)
    assert flush_outbox(conn, c, 7, MORNING) == 1
    assert c.sent[-1] == "fatura vence"


def test_digest_row_not_sent_in_time_also_waits(conn):
    conn.execute("INSERT INTO alerts(key, rule, target, urgency, text, status, silenceable, created_at)"
                 " VALUES ('d', 'r', 'd', 'digest', 'item', 'pending_digest', 0, ?)",
                 (DAY.isoformat(),))
    build_digest(conn, datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc), VigiaConfig())  # 20:00
    assert urgencies(conn) == ["digest"]
    c = Client()
    assert flush_outbox(conn, c, 7, NIGHT) == 0 and c.sent == []
    assert flush_outbox(conn, c, 7, MORNING) == 1


def test_row_without_urgency_counts_as_non_urgent(conn):
    conn.execute("INSERT INTO outbox(text, not_before, created_at) VALUES ('antiga', ?, ?)",
                 (DAY.isoformat(), DAY.isoformat()))
    assert urgencies(conn) == ["immediate"]
    assert flush_outbox(conn, Client(), 7, NIGHT) == 0


def test_quiet_hours_come_from_the_config(conn):
    queue(conn, "immediate", "x")
    cfg = VigiaConfig(quiet_start=20, quiet_end=11)
    assert flush_outbox(conn, Client(), 7, DAY, cfg=cfg) == 0  # 10:00 ainda é silêncio aqui
    assert flush_outbox(conn, Client(), 7, DAY) == 1


def test_bot_iteration_applies_the_rule(conn):
    queue(conn, "immediate", "calmo")
    queue(conn, "urgent", "pressa")
    conn.commit()
    c = Client()
    bot_iteration(conn, c, 7, NIGHT)
    assert c.sent == ["pressa"]
    bot_iteration(conn, c, 7, MORNING)
    assert c.sent == ["pressa", "calmo"]


def test_first_run_inventory_is_non_urgent(conn):
    run_vigia(conn, DAY)
    assert urgencies(conn) == ["immediate"]


# --- migração do banco que já existe ---

OLD_OUTBOX = """CREATE TABLE outbox (
    id INTEGER PRIMARY KEY, text TEXT NOT NULL, buttons_json TEXT, not_before TEXT NOT NULL,
    created_at TEXT NOT NULL, sent_at TEXT, attempts INT NOT NULL DEFAULT 0, last_error TEXT,
    telegram_message_id INT) STRICT"""


def old_db(tmp_path):
    conn = connect(tmp_path / "fin.db")
    conn.execute(OLD_OUTBOX)
    conn.execute("INSERT INTO outbox(text, not_before, created_at) VALUES ('pendente', 'a', 'b')")
    conn.commit()
    return conn


def backups(tmp_path):
    return list(tmp_path.glob("fin.db.bak-pre-outbox-urgencia-*"))


def columns(conn):
    return [r[1] for r in conn.execute("PRAGMA table_info(outbox)")]


def test_migration_backs_up_then_adds_the_column_once(tmp_path):
    conn = old_db(tmp_path)
    migrate(conn)
    migrate(conn)
    assert urgencies(conn) == ["immediate"]
    [backup] = backups(tmp_path)
    copy = sqlite3.connect(backup)
    try:
        assert "urgency" not in columns(copy)  # cópia de antes da mudança
        assert copy.execute("SELECT text FROM outbox").fetchone()[0] == "pendente"
    finally:
        copy.close()
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE outbox SET urgency = 'talvez'")


def test_new_database_needs_no_backup(tmp_path):
    conn = connect(tmp_path / "fin.db")
    migrate(conn)
    migrate(conn)
    assert "urgency" in columns(conn) and backups(tmp_path) == []


def test_no_change_without_a_good_backup(tmp_path, monkeypatch):
    conn = old_db(tmp_path)

    def broken(path):
        raise sqlite3.OperationalError("disco cheio")

    monkeypatch.setattr(fin_db, "_open_backup", broken)
    with pytest.raises(sqlite3.OperationalError):
        migrate(conn)
    assert "urgency" not in columns(conn)
