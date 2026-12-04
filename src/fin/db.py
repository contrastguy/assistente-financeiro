"""Acesso ao SQLite e migração."""
from __future__ import annotations

import sqlite3
from importlib import resources
from pathlib import Path

from fin.normalize import fold

SCHEMA_VERSION = 1


def connect(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    # WAL: leitura (fin saldo etc.) não bloqueia o sync agendado; busy_timeout espera o lock
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.create_function("fold", 1, fold, deterministic=True)
    return conn


_PROPOSAL_COLS = ("id, kind, payload_json, summary, status, created_at, expires_at, decided_at,"
                  " telegram_message_id")


def _table_sql(conn: sqlite3.Connection, name: str) -> str | None:
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                       (name,)).fetchone()
    return row[0] if row else None


def _prepare_proposals(conn: sqlite3.Connection) -> None:
    """O CHECK de proposals.kind não muda com ALTER: se a tabela ainda tem o DDL da E2 (sem
    set_goal), ela é renomeada e recriada pelo schema.sql; `_finish_proposals` copia as linhas."""
    sql = _table_sql(conn, "proposals")
    if sql is not None and "set_goal" not in sql and _table_sql(conn, "proposals_old") is None:
        conn.execute("ALTER TABLE proposals RENAME TO proposals_old")
        conn.commit()


def _finish_proposals(conn: sqlite3.Connection) -> None:
    if _table_sql(conn, "proposals_old") is None:
        return
    conn.execute(f"INSERT OR IGNORE INTO proposals({_PROPOSAL_COLS})"
                 f" SELECT {_PROPOSAL_COLS} FROM proposals_old")
    conn.execute("DROP TABLE IF EXISTS proposals_old")
    conn.commit()


def migrate(conn: sqlite3.Connection) -> None:
    sql = resources.files("fin").joinpath("schema.sql").read_text(encoding="utf-8")
    _prepare_proposals(conn)
    conn.executescript(sql)
    _finish_proposals(conn)
    if conn.execute("select count(*) from schema_version").fetchone()[0] == 0:
        conn.execute("insert into schema_version(version) values (?)", (SCHEMA_VERSION,))
    conn.commit()
