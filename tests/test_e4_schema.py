"""E4: tabelas do fechamento mensal (aditivas: nenhum ALTER, nenhuma tabela recriada)."""
import sqlite3

import pytest

from fin.db import connect, migrate


def test_tables_exist_and_migrate_is_idempotent(tmp_path):
    conn = connect(tmp_path / "x.db")
    migrate(conn)
    migrate(conn)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"monthly_reports", "report_items"} <= names


def test_existing_data_survives_adding_the_tables(tmp_path):
    conn = connect(tmp_path / "x.db")
    migrate(conn)
    conn.execute("INSERT INTO outbox(text, not_before, created_at) VALUES ('oi', 'a', 'b')")
    conn.execute("DROP TABLE report_items")
    conn.execute("DROP TABLE monthly_reports")  # banco no formato da E3
    conn.commit()
    migrate(conn)
    assert conn.execute("SELECT text FROM outbox").fetchone()[0] == "oi"
    assert conn.execute("SELECT count(*) FROM monthly_reports").fetchone()[0] == 0


def _report(conn, month="2026-11"):
    conn.execute("INSERT INTO monthly_reports(month, generated_at, closing_json, ai_status, text)"
                 " VALUES (?, 'a', '{}', 'ok', 't')", (month,))


def test_month_is_unique_and_validated(conn):
    _report(conn)
    with pytest.raises(sqlite3.IntegrityError):
        _report(conn)
    for bad in ("2026-13", "26-11", "novembro", "2026-1"):
        with pytest.raises(sqlite3.IntegrityError):
            _report(conn, bad)


def test_ai_status_and_item_kind_are_closed(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO monthly_reports(month, generated_at, closing_json, ai_status,"
                     " text) VALUES ('2026-10', 'a', '{}', 'talvez', 't')")
    _report(conn)
    conn.execute("INSERT INTO report_items(month, seq, kind, body, not_before)"
                 " VALUES ('2026-11', 0, 'text', 'x', 'a')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO report_items(month, seq, kind, body, not_before)"
                     " VALUES ('2026-11', 1, 'video', 'x', 'a')")
    with pytest.raises(sqlite3.IntegrityError):  # (month, seq) único
        conn.execute("INSERT INTO report_items(month, seq, kind, body, not_before)"
                     " VALUES ('2026-11', 0, 'text', 'y', 'a')")
    with pytest.raises(sqlite3.IntegrityError):  # item de mês sem relatório
        conn.execute("INSERT INTO report_items(month, seq, kind, body, not_before)"
                     " VALUES ('2026-09', 0, 'text', 'y', 'a')")
