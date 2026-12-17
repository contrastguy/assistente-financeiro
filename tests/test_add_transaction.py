"""Proposta `add_transaction`: lançamento manual (ex.: comprovante), só grava no botão."""
import json
import sqlite3
from datetime import date, datetime, timezone

import pytest

from fin.chat import proposals as P
from fin.db import connect, migrate
from fin.reconcile import reconcile
from tests.factories import add_account, add_item, add_tx

TODAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(conn):
    add_item(conn)
    add_account(conn, name="Banco A")
    add_account(conn, name="Cartão B", type="CREDIT", subtype="CREDIT_CARD", tail="9999")
    return conn


def raw(**kw):
    base = {"kind": "add_transaction", "account": "Banco A", "date": "2026-12-05",
            "amount_cents": 13742, "direction": "saida", "description": "Padaria Exemplo"}
    base.update(kw)
    return base


def rows(conn):
    return conn.execute("SELECT account_id, source, date, description, amount_cents, status,"
                        " duplicate_of, external_id FROM transactions"
                        " WHERE source = 'ofx'").fetchall()


def create(db, **kw):
    parsed = P.parse_proposal(db, raw(**kw), TODAY)
    assert isinstance(parsed, P.ValidProposal), parsed
    return P.create(db, parsed, NOW, TODAY)


def test_nothing_is_written_until_applied(db):
    pid = create(db)
    assert rows(db) == []
    summary = db.execute("SELECT summary FROM proposals WHERE id=?", (pid,)).fetchone()[0]
    for piece in ("gasto", "R$ 137,42", "05/12/2026", "Padaria Exemplo", "Banco A"):
        assert piece in summary
    result = P.apply(db, pid, NOW)
    assert result.status == "applied"
    (r,) = rows(db)
    assert (r["date"], r["description"], r["amount_cents"], r["status"]) == (
        "2026-12-05", "Padaria Exemplo", -13742, "POSTED")
    assert r["external_id"].startswith(f"{r['account_id']}:REC-")
    assert P.apply(db, pid, NOW).status == "already_decided" and len(rows(db)) == 1


def test_entry_is_positive_and_card_account_allowed(db):
    P.apply(db, create(db, account="Cartão B", direction="entrada"), NOW)
    assert rows(db)[0]["amount_cents"] == 13742


def test_two_equal_receipts_confirmed_twice_are_two_entries(db):
    P.apply(db, create(db), NOW)
    P.apply(db, create(db), NOW)
    assert len(rows(db)) == 2


@pytest.mark.parametrize("change", [
    {"account": "Nada"}, {"date": "2026-12-08"}, {"date": "2025-01-01"}, {"date": "ontem"},
    {"date": None}, {"amount_cents": 0}, {"amount_cents": -5}, {"amount_cents": 1.5},
    {"amount_cents": True}, {"amount_cents": 10**12}, {"direction": "debito"},
    {"description": "a"}, {"description": "x\ny"}, {"description": 5},
])
def test_invalid(db, change):
    assert isinstance(P.parse_proposal(db, raw(**change), TODAY), P.ProposalError)


def test_description_is_masked(db):
    parsed = P.parse_proposal(db, raw(description="PIX 123.456.789-09"), TODAY)
    assert "123.456" not in parsed.payload["description"]


def test_summary_warns_about_same_value_already_there(db):
    add_tx(db, 1, "2026-12-04", "PADARIA EXEMPLO LTDA", -13742)
    pid = create(db)
    summary = db.execute("SELECT summary FROM proposals WHERE id=?", (pid,)).fetchone()[0]
    assert "Atenção" in summary and "04/12/2026" in summary


def test_bank_bringing_the_same_value_later_does_not_count_twice(db):
    P.apply(db, create(db), NOW)
    tx = add_tx(db, 1, "2026-12-06", "PADARIA EXEMPLO LTDA", -13742)
    db.execute("UPDATE transactions SET item_id='it1' WHERE id=?", (tx,))
    reconcile(db, 1)
    assert rows(db)[0]["duplicate_of"] == tx


def test_already_brought_by_the_bank_says_so(db):
    tx = add_tx(db, 1, "2026-12-05", "PADARIA", -13742)
    db.execute("UPDATE transactions SET item_id='it1' WHERE id=?", (tx,))
    result = P.apply(db, create(db), NOW)
    assert "não conta" in result.message and rows(db)[0]["duplicate_of"] == tx


E7_PROPOSALS = """
CREATE TABLE proposals (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('set_budget','clear_budget','add_category_rule','add_watch_rule',
                                  'set_account_share','set_goal','remove_goal','set_card_share')),
    payload_json TEXT NOT NULL,
    summary TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','applied','cancelled','expired')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    telegram_message_id INT
) STRICT;
"""


def test_migration_backs_up_then_accepts_the_new_kind(tmp_path):
    path = tmp_path / "fin.db"
    conn = connect(path)
    conn.executescript(E7_PROPOSALS)
    conn.execute("INSERT INTO proposals(id, kind, payload_json, summary, status, created_at,"
                 " expires_at) VALUES (4, 'set_goal', '{}', 's', 'pending', 'a', 'b')")
    conn.commit()
    migrate(conn)
    migrate(conn)
    backups = list(tmp_path.glob("fin.db.bak-pre-e9-0-base-*"))
    assert len(backups) == 1
    old = sqlite3.connect(backups[0])
    assert "add_transaction" not in old.execute(
        "SELECT sql FROM sqlite_master WHERE name='proposals'").fetchone()[0]
    old.close()
    conn.execute("INSERT INTO proposals(kind, payload_json, summary, status, created_at,"
                 " expires_at) VALUES ('add_transaction', ?, 's', 'pending', 'a', 'b')",
                 (json.dumps({}),))
    assert [r[0] for r in conn.execute("SELECT id FROM proposals ORDER BY id")] == [4, 5]
    conn.close()


def test_new_database_needs_no_backup(tmp_path):
    conn = connect(tmp_path / "fin.db")
    migrate(conn)
    migrate(conn)
    assert list(tmp_path.glob("fin.db.bak-*")) == []
    conn.close()
