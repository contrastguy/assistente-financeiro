"""Migrações numeradas (E9.0): banco v1 (o de produção antes da E9) vai para a versão 2 com
backup antes, uma vez só, sem perder linha; banco novo já nasce na versão mais recente."""
import sqlite3
import threading
from pathlib import Path

import pytest

from fin import db as fin_db
from fin.db import SCHEMA_VERSION, connect, migrate

# schema.sql exatamente como estava no commit 67ed5cc (último antes da E9), congelado
V1_SCHEMA = (Path(__file__).parent / "fixtures" / "schema_v1.sql").read_text(encoding="utf-8")
NEW_TABLES = {"account_snapshots", "api_quota", "api_cache", "message_details"}


def v1_db(tmp_path):
    conn = connect(tmp_path / "fin.db")
    conn.executescript(V1_SCHEMA)
    conn.execute("INSERT INTO schema_version(version) VALUES (1)")  # o código antigo gravava 1
    for i, kind in enumerate(("set_budget", "set_goal", "add_transaction"), start=3):
        conn.execute("INSERT INTO proposals(id, kind, payload_json, summary, status, created_at,"
                     " expires_at) VALUES (?, ?, '{}', 's', 'pending', 'a', 'b')", (i, kind))
    conn.execute("INSERT INTO outbox(text, not_before, created_at) VALUES ('pendente', 'a', 'b')")
    conn.execute("INSERT INTO alerts(key, rule, target, urgency, text, status, silenceable,"
                 " created_at) VALUES ('k', 'r', 't', 'immediate', 'x', 'queued', 0, 'a')")
    conn.commit()
    return conn


def backups(tmp_path):
    return list(tmp_path.glob("fin.db.bak-pre-e9-0-base-*"))


def counts(conn):
    return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            for t in ("proposals", "outbox", "alerts")}


def proposals_sql(conn):
    return conn.execute("SELECT sql FROM sqlite_master WHERE name='proposals'").fetchone()[0]


def tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def outbox_columns(conn):
    return {r[1] for r in conn.execute("PRAGMA table_info(outbox)")}


def versions(conn):
    return [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY version")]


def test_v1_goes_to_v2_with_one_backup_and_the_same_rows(tmp_path):
    conn = v1_db(tmp_path)
    before = counts(conn)
    migrate(conn)
    migrate(conn)  # idempotente: sem segundo backup
    assert versions(conn) == [1, SCHEMA_VERSION] and SCHEMA_VERSION == 2
    assert counts(conn) == before
    assert [r[0] for r in conn.execute("SELECT id FROM proposals ORDER BY id")] == [3, 4, 5]
    [backup] = backups(tmp_path)
    old = sqlite3.connect(backup)
    try:  # a cópia é do banco antes de qualquer mudança
        assert "CHECK (kind IN" in proposals_sql(old)
        assert not (NEW_TABLES & tables(old))
        assert "source" not in outbox_columns(old)
        assert versions(old) == [1]
    finally:
        old.close()


def test_new_kind_accepted_without_schema_change(tmp_path):
    conn = v1_db(tmp_path)
    migrate(conn)
    conn.execute("INSERT INTO proposals(kind, payload_json, summary, status, created_at,"
                 " expires_at) VALUES ('add_agent', '{}', 's', 'pending', 'a', 'b')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO proposals(kind, payload_json, summary, status, created_at,"
                     " expires_at) VALUES ('add_agent', '{}', 's', 'talvez', 'a', 'b')")


def test_rebuilt_table_keeps_the_comment_old_code_looks_for(tmp_path):
    """Num rollback para o código de antes da E9, ele procura "add_transaction" no DDL; sem o
    texto, recriaria a tabela com o CHECK antigo."""
    conn = v1_db(tmp_path)
    migrate(conn)
    sql = proposals_sql(conn)
    assert "add_transaction" in sql and "CHECK (kind IN" not in sql
    assert "proposals_new" not in tables(conn)


def test_outbox_gains_source_format_expiry_and_new_tables_exist(tmp_path):
    conn = v1_db(tmp_path)
    migrate(conn)
    assert {"source", "format", "expires_at"} <= outbox_columns(conn)
    row = conn.execute("SELECT source, format, expires_at, urgency FROM outbox").fetchone()
    assert tuple(row) == (None, "text", None, "immediate")  # linha antiga é texto puro
    assert NEW_TABLES <= tables(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE outbox SET format = 'markdown'")


def test_current_writers_are_plain_text_and_html_must_be_explicit(conn):
    """Os escritores de antes da E9 não sabem da coluna: caem no padrão 'text'. HTML só com
    format='html' gravado por quem escreve."""
    from datetime import datetime, timezone

    from fin.telegram.delivery import build_digest
    from fin.vigia.config import VigiaConfig
    from fin.vigia.rules import Candidate
    from fin.vigia.runner import VigiaReport, _process_new

    day = datetime(2026, 12, 4, 13, 0, tzinfo=timezone.utc)
    c = Candidate("k:a & b", "r", "t:a", "immediate", "a & b < c", silenceable=False)
    _process_new(conn, c, day, VigiaConfig(), VigiaReport(False, 0, 0, 0, 0))
    conn.execute("INSERT INTO alerts(key, rule, target, urgency, text, status, silenceable,"
                 " created_at) VALUES ('d', 'r', 'd', 'digest', 'item', 'pending_digest', 0, ?)",
                 (day.isoformat(),))
    build_digest(conn, datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc), VigiaConfig())
    assert [r[0] for r in conn.execute("SELECT format FROM outbox ORDER BY id")] == ["text", "text"]
    conn.execute("INSERT INTO outbox(text, not_before, created_at, format)"
                 " VALUES ('<b>x</b>', 'a', 'b', 'html')")
    assert conn.execute("SELECT format FROM outbox ORDER BY id DESC").fetchone()[0] == "html"


def test_new_tables_constraints(tmp_path):
    conn = v1_db(tmp_path)
    migrate(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO api_quota(provider, day, bucket, calls)"
                     " VALUES ('alphavantage', '2026-12-18', 'outro', 1)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO account_snapshots(account_id, date, balance_cents, captured_at,"
                     " source) VALUES (999, '2026-12-18', 1, 'a', 'pluggy')")  # conta não existe


def test_no_change_without_a_good_backup(tmp_path, monkeypatch):
    conn = v1_db(tmp_path)
    before_tables, before_sql = tables(conn), proposals_sql(conn)

    def broken(path):
        raise sqlite3.OperationalError("disco cheio")

    monkeypatch.setattr(fin_db, "_open_backup", broken)
    with pytest.raises(sqlite3.OperationalError):
        migrate(conn)
    assert versions(conn) == [1]
    assert tables(conn) == before_tables and proposals_sql(conn) == before_sql
    assert "source" not in outbox_columns(conn)
    assert list(tmp_path.glob("fin.db.bak-*")) == []


def test_failed_step_rolls_back_everything(tmp_path, monkeypatch):
    conn = v1_db(tmp_path)

    def half_done(c):
        c.execute("ALTER TABLE outbox ADD COLUMN source TEXT")
        raise RuntimeError("caiu no meio")

    monkeypatch.setattr(fin_db, "MIGRATIONS", ((2, "e9-0-base", half_done),))
    with pytest.raises(RuntimeError):
        migrate(conn)
    assert versions(conn) == [1] and "source" not in outbox_columns(conn)
    monkeypatch.undo()
    migrate(conn)  # na próxima vez a migração roda inteira
    assert versions(conn) == [1, 2] and "source" in outbox_columns(conn)


def test_fresh_database_is_born_at_the_latest_version(tmp_path):
    conn = connect(tmp_path / "fin.db")
    migrate(conn)
    migrate(conn)
    assert versions(conn) == [SCHEMA_VERSION]
    assert "add_transaction" in proposals_sql(conn) and NEW_TABLES <= tables(conn)
    assert list(tmp_path.glob("fin.db.bak-*")) == []


def test_concurrent_migrate_of_a_v1_database(tmp_path):
    v1_db(tmp_path).close()
    path = tmp_path / "fin.db"
    errors: list[BaseException] = []

    def migrator():
        try:
            for _ in range(10):
                conn = connect(path)
                migrate(conn)
                conn.close()
        except BaseException as exc:  # noqa: BLE001 - o teste quer ver qualquer falha
            errors.append(exc)

    ms = [threading.Thread(target=migrator) for _ in range(4)]
    for t in ms:
        t.start()
    for t in ms:
        t.join()
    assert errors == []
    conn = connect(path)
    assert versions(conn) == [1, 2]
    assert [r[0] for r in conn.execute("SELECT id FROM proposals ORDER BY id")] == [3, 4, 5]
    conn.close()
