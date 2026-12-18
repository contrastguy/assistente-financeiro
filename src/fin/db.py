"""Acesso ao SQLite e migração."""
from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime
from importlib import resources
from pathlib import Path

from fin.normalize import fold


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


def _finish_proposals(conn: sqlite3.Connection) -> None:
    """Sobra de uma recriação antiga interrompida (código de antes da E9 renomeava `proposals`
    para `proposals_old`): copia as linhas para a tabela nova e apaga a velha."""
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


def _schema_sql() -> str:
    return resources.files("fin").joinpath("schema.sql").read_text(encoding="utf-8")


def _create_sql(name: str) -> str:
    """O `CREATE TABLE IF NOT EXISTS <name> (...) STRICT;` do schema.sql (fonte única do DDL)."""
    m = re.search(rf"CREATE TABLE IF NOT EXISTS {name} \(.*?\) STRICT;", _schema_sql(), re.S)
    if m is None:  # pragma: no cover - schema.sql quebrado é erro de programação
        raise RuntimeError(f"DDL de {name} não encontrado no schema.sql")
    return m.group(0)


def _version(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version").fetchone()[0]


# --- migrações numeradas -------------------------------------------------------------------
# Cada passo roda uma vez, numa transação só (BEGIN IMMEDIATE), com backup pela API do SQLite
# antes. Banco novo nasce direto na versão mais alta pelo schema.sql, sem backup. A versão é a
# MAX(version) de schema_version; o esquema antigo é reconhecido pela versão, nunca pelo texto
# do DDL.


def _rebuild_proposals(conn: sqlite3.Connection) -> None:
    """Recria `proposals` com o DDL atual do schema.sql (sem CHECK em `kind`: o tipo é validado
    no código). Mesmas colunas e linhas; a contagem é conferida antes de apagar a velha."""
    ddl = _create_sql("proposals").replace("IF NOT EXISTS proposals (", "proposals_new (", 1)
    conn.execute("DROP TABLE IF EXISTS proposals_new")
    conn.execute(ddl)
    conn.execute(f"INSERT INTO proposals_new({_PROPOSAL_COLS}) SELECT {_PROPOSAL_COLS} FROM proposals")
    before = conn.execute("SELECT count(*) FROM proposals").fetchone()[0]
    after = conn.execute("SELECT count(*) FROM proposals_new").fetchone()[0]
    if before != after:  # pragma: no cover - INSERT ... SELECT da mesma transação
        raise sqlite3.IntegrityError(f"proposals: {before} linhas antes, {after} depois")
    conn.execute("DROP TABLE proposals")
    conn.execute("ALTER TABLE proposals_new RENAME TO proposals")


_E9_0_TABLES = ("account_snapshots", "api_quota", "api_cache", "message_details")
_E9_0_OUTBOX = (("source", "TEXT"),
                # padrão 'text': as linhas antigas e os escritores de hoje são texto puro
                ("format", "TEXT NOT NULL DEFAULT 'text' CHECK (format IN ('text','html'))"),
                ("expires_at", "TEXT"))


def _m2(conn: sqlite3.Connection) -> None:
    """E9.0: saldo diário, cota/cache da Alpha Vantage, detalhes persistentes, `outbox` com
    origem/formato/validade e `proposals` sem CHECK em `kind`."""
    for name in _E9_0_TABLES:
        conn.execute(_create_sql(name))
    for column, decl in _E9_0_OUTBOX:
        if not _has_column(conn, "outbox", column):
            conn.execute(f"ALTER TABLE outbox ADD COLUMN {column} {decl}")
    _rebuild_proposals(conn)


Migration = tuple[int, str, Callable[[sqlite3.Connection], None]]
MIGRATIONS: tuple[Migration, ...] = ((2, "e9-0-base", _m2),)
SCHEMA_VERSION = MIGRATIONS[-1][0]


def _first_pending(conn: sqlite3.Connection) -> Migration | None:
    """Primeira migração que falta num banco que já existe (sem schema_version conta como 0)."""
    current = _version(conn) if _table_sql(conn, "schema_version") is not None else 0
    return next((m for m in MIGRATIONS if m[0] > current), None)


def _run_migrations(conn: sqlite3.Connection, backed_up: int | None = None) -> None:
    for version, label, step in MIGRATIONS:
        if _version(conn) >= version:
            continue
        if version != backed_up:
            _backup(conn, label)  # se a cópia falha, o erro sobe e nada muda
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")  # outro processo migrando espera aqui (busy_timeout)
        try:
            if _version(conn) < version:  # outro processo pode ter terminado enquanto esperávamos
                step(conn)
                conn.execute("INSERT INTO schema_version(version) VALUES (?)", (version,))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def migrate(conn: sqlite3.Connection) -> None:
    fresh = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0] == 0
    _add_outbox_urgency(conn)  # primeiro: o backup é do banco como estava
    if _table_sql(conn, "outbox") is not None and _table_sql(conn, "investor_profiles") is None:
        _backup(conn, "e7-carteira")  # banco que já existe vai ganhar as tabelas da E7
    # o schema.sql abaixo já cria as tabelas novas num banco antigo: o backup da primeira
    # migração que falta vem antes dele
    first = None if fresh else _first_pending(conn)
    if first is not None:
        _backup(conn, first[1])
    conn.executescript(_schema_sql())
    _finish_proposals(conn)
    if _version(conn) == 0:
        # banco novo já nasce no esquema mais recente; um antigo ainda sem versão é o 1
        conn.execute("INSERT INTO schema_version(version) VALUES (?)",
                     (SCHEMA_VERSION if fresh else 1,))
    conn.commit()
    _run_migrations(conn, backed_up=first[0] if first is not None else None)
