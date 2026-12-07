"""Acesso ao SQLite e migração."""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime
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
    """O CHECK de proposals.kind não muda com ALTER: se a tabela ainda tem um DDL antigo (sem
    add_transaction), faz backup, renomeia e deixa o schema.sql recriar; `_finish_proposals`
    copia as linhas."""
    sql = _table_sql(conn, "proposals")
    if (sql is not None and "add_transaction" not in sql
            and _table_sql(conn, "proposals_old") is None):
        _backup(conn, "arquivos")
        conn.execute("ALTER TABLE proposals RENAME TO proposals_old")
        conn.commit()


def _finish_proposals(conn: sqlite3.Connection) -> None:
    if _table_sql(conn, "proposals_old") is None:
        return
    conn.execute(f"INSERT OR IGNORE INTO proposals({_PROPOSAL_COLS})"
                 f" SELECT {_PROPOSAL_COLS} FROM proposals_old")
    conn.execute("DROP TABLE IF EXISTS proposals_old")
    conn.commit()


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(r[1] == column for r in conn.execute(f"PRAGMA table_info({table})"))


def _open_backup(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path)


def _backup(conn: sqlite3.Connection, label: str) -> None:
    """Cópia consistente do banco ao lado dele (<banco>.bak-pre-<label>-<quando>-<pid>), antes de
    uma mudança de schema. Se a cópia falha, o erro sobe e nada é alterado."""
    path = next(r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main")
    if not path:  # banco em memória
        return
    dest = Path(f"{path}.bak-pre-{label}-{datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}")
    copy = _open_backup(dest)
    try:
        conn.backup(copy)
    except BaseException:
        copy.close()
        dest.unlink(missing_ok=True)
        raise
    copy.close()


def _add_outbox_urgency(conn: sqlite3.Connection) -> None:
    """outbox.urgency em banco que já existe (só ADD COLUMN, com backup antes). Linhas antigas
    ficam com o default 'immediate', ou seja, não urgentes."""
    if _table_sql(conn, "outbox") is None or _has_column(conn, "outbox", "urgency"):
        return
    _backup(conn, "outbox-urgencia")
    try:
        conn.execute("ALTER TABLE outbox ADD COLUMN urgency TEXT NOT NULL DEFAULT 'immediate'"
                     " CHECK (urgency IN ('urgent','immediate','digest'))")
    except sqlite3.OperationalError:
        if not _has_column(conn, "outbox", "urgency"):  # senão: outro processo criou no meio-tempo
            raise
    conn.commit()


def migrate(conn: sqlite3.Connection) -> None:
    sql = resources.files("fin").joinpath("schema.sql").read_text(encoding="utf-8")
    _add_outbox_urgency(conn)  # primeiro: o backup é do banco como estava
    if _table_sql(conn, "outbox") is not None and _table_sql(conn, "investor_profiles") is None:
        _backup(conn, "e7-carteira")  # banco que já existe vai ganhar as tabelas da E7
    _prepare_proposals(conn)
    conn.executescript(sql)
    _finish_proposals(conn)
    if conn.execute("select count(*) from schema_version").fetchone()[0] == 0:
        conn.execute("insert into schema_version(version) values (?)", (SCHEMA_VERSION,))
    conn.commit()
