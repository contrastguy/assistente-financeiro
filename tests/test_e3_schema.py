"""E3: tabelas novas e migração do CHECK de proposals.kind (banco já em produção no formato E2)."""
import sqlite3

import pytest

from fin.db import connect, migrate

E2_PROPOSALS = """
CREATE TABLE proposals (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('set_budget','clear_budget','add_category_rule','add_watch_rule',
                                  'set_account_share')),
    payload_json TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','applied','cancelled','expired')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    telegram_message_id INT
) STRICT;
"""


def _insert(conn, kind, id=None):
    conn.execute("INSERT INTO proposals(id, kind, payload_json, summary, status, created_at,"
                 " expires_at) VALUES (?, ?, '{}', 's', 'pending', 'a', 'b')", (id, kind))


def test_new_tables_exist(conn):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"market_series", "market_focus", "market_tesouro", "market_meta", "transaction_cards",
            "card_weights", "goals", "goal_accounts"} <= names


def test_new_proposal_kinds_accepted(conn):
    # desde a migração 2 o banco não lista os tipos: quem valida é chat/proposals.py
    for kind in ("set_goal", "remove_goal", "set_card_share", "add_transaction", "add_agent"):
        _insert(conn, kind)
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, None)


def test_migrate_rebuilds_old_proposals_table_keeping_rows(tmp_path):
    path = tmp_path / "old.db"
    conn = connect(path)
    conn.executescript(E2_PROPOSALS)
    _insert(conn, "set_budget", 7)
    _insert(conn, "add_watch_rule", 9)
    conn.commit()
    migrate(conn)
    rows = conn.execute("SELECT id, kind, status FROM proposals ORDER BY id").fetchall()
    assert [(r[0], r[1], r[2]) for r in rows] == [(7, "set_budget", "pending"),
                                                   (9, "add_watch_rule", "pending")]
    _insert(conn, "set_goal")  # tipo que o CHECK antigo recusava
    assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='proposals_old'").fetchone()[0] == 0
    migrate(conn)  # idempotente
    assert conn.execute("SELECT count(*) FROM proposals").fetchone()[0] == 3


def test_migrate_resumes_after_interrupted_rebuild(tmp_path):
    conn = connect(tmp_path / "old.db")
    conn.executescript(E2_PROPOSALS)
    _insert(conn, "set_budget", 3)
    conn.execute("ALTER TABLE proposals RENAME TO proposals_old")  # parou no meio
    conn.commit()
    migrate(conn)
    assert conn.execute("SELECT id FROM proposals").fetchall()[0][0] == 3
    assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='proposals_old'").fetchone()[0] == 0
