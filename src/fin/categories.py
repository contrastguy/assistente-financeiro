"""Regras de categoria do usuario. A categoria efetiva e calculada na view v_transactions."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone


def add_rule(conn: sqlite3.Connection, pattern: str, category: str) -> int:
    """Insere uma regra (substring sem diferenciar maiusculas/acentos). Nao faz commit."""
    if not pattern or not pattern.strip():
        raise ValueError("padrao da regra nao pode ser vazio")
    if not category or not category.strip():
        raise ValueError("categoria da regra nao pode ser vazia")
    cur = conn.execute(
        "INSERT INTO category_rules(pattern, category, created_at) VALUES (?, ?, ?)",
        (pattern, category, datetime.now(timezone.utc).isoformat(timespec="seconds")))
    return cur.lastrowid


def list_rules(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT id, pattern, category, created_at FROM category_rules ORDER BY id").fetchall()
    return [dict(r) for r in rows]
