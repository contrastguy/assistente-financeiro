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


def migrate(conn: sqlite3.Connection) -> None:
    sql = resources.files("fin").joinpath("schema.sql").read_text(encoding="utf-8")
    conn.executescript(sql)
    if conn.execute("select count(*) from schema_version").fetchone()[0] == 0:
        conn.execute("insert into schema_version(version) values (?)", (SCHEMA_VERSION,))
    conn.commit()
